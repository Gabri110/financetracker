import os
import csv
import hmac
import io
import json
import re
import secrets
import sqlite3
import ssl
import hashlib
import threading
import time
import traceback
import shutil
import zipfile
import importlib
import importlib.util
import pathlib
import unicodedata
from decimal import Decimal, InvalidOperation
from collections import defaultdict
from datetime import datetime, timedelta
from urllib.error import HTTPError
from urllib import request as urllib_request
from urllib.parse import quote_plus, parse_qs, unquote, urlsplit
import xml.etree.ElementTree as ET

import certifi
from flask import Flask, render_template, request, redirect, url_for, flash, g, jsonify, send_file, abort
from flask import has_app_context, session
import sync_connectors
from sync_connectors import SyncError
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from werkzeug.exceptions import HTTPException
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # python-dotenv is optional; plain env vars still work
    pass

# Use pbkdf2 method since scrypt may not be available on all systems
def hash_password(password):
    return generate_password_hash(password, method='pbkdf2:sha256')

app = Flask(__name__)


# Placeholder keys published in this repo's history (old code, docker-compose,
# .env.example). Anyone can sign a session cookie with them, so never accept one.
PUBLIC_PLACEHOLDER_SECRET_KEYS = {
    'dev-secret-key-change-in-production',
    'change-this-in-production',
    'your-secret-key-change-this-in-production',
    'your-random-secret-key',
    'your-secret-key-here',
    'change-me',
    'changeme',
    'secret',
}
SECRET_KEY_MIN_LENGTH = 16


def check_secret_key(key, source, remedy):
    if key.lower() in PUBLIC_PLACEHOLDER_SECRET_KEYS or len(key) < SECRET_KEY_MIN_LENGTH:
        raise RuntimeError(
            f'{source} is a published placeholder or shorter than '
            f'{SECRET_KEY_MIN_LENGTH} characters. {remedy}'
        )


def load_secret_key():
    """Use SECRET_KEY from the environment, else a random key persisted in
    SECRET_KEY_FILE (default instance/secret_key)."""
    key = os.environ.get('SECRET_KEY', '').strip()
    if key:
        check_secret_key(key, 'SECRET_KEY', 'Unset it to use a generated key.')
        return key
    path = os.environ.get('SECRET_KEY_FILE') or os.path.join(app.instance_path, 'secret_key')
    try:
        with open(path, encoding='utf-8') as handle:
            key = handle.read().strip()
    except FileNotFoundError:
        key = ''
    if key:
        # A hand-edited key file gets the same check as the environment variable.
        check_secret_key(key, f'The key in {path}', 'Delete the file to have a new key generated.')
    else:
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        key = secrets.token_hex(32)
        # Written to a private temp file, then linked into place: the key file never
        # exists empty, and when two gunicorn workers race, both use the winner's key.
        tmp = f'{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp'
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(key)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            try:
                os.link(tmp, path)
            except FileExistsError:
                with open(path, encoding='utf-8') as handle:
                    existing = handle.read().strip()
                if existing:
                    key = existing
                else:
                    os.replace(tmp, path)  # an empty file left by an old crash
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    return key


app.config['SECRET_KEY'] = load_secret_key()
app.config['DATABASE'] = os.environ.get('DATABASE', 'finance.db')
# Registration is open until the first user exists; REGISTRATION_ENABLED=true keeps it open.
app.config['REGISTRATION_ENABLED'] = os.environ.get('REGISTRATION_ENABLED', '').lower() == 'true'
# Host allow-list: a DNS-rebinding site (attacker.example -> 127.0.0.1) gets a 400
# instead of same-origin access. Add a reverse-proxy name via TRUSTED_HOSTS=a,b.
def parse_trusted_hosts(value):
    """localhost is always included: a rebinding attacker's Host is their own domain,
    and the Docker healthcheck uses localhost. A blank value never turns the check off."""
    extra = [host.strip() for host in (value or '').split(',') if host.strip()]
    return ['localhost', '127.0.0.1'] + [host for host in extra if host not in ('localhost', '127.0.0.1')]


app.config['TRUSTED_HOSTS'] = parse_trusted_hosts(os.environ.get('TRUSTED_HOSTS'))
# A dedicated name: other apps on localhost (any port) would clobber 'session'.
app.config['SESSION_COOKIE_NAME'] = 'financetracker_session'
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
# Also bounds how long a copied cookie stays valid (signature max age).
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=12)
app.config['MAX_CONTENT_LENGTH'] = 25 * 1024 * 1024
BACKUP_MAX_MEMBERS = 500
BACKUP_MAX_MEMBER_BYTES = 50 * 1024 * 1024
BACKUP_MAX_TOTAL_BYTES = 200 * 1024 * 1024
CATEGORY_COLOR_RE = re.compile(r'^#[0-9a-fA-F]{6}$')
DEFAULT_CATEGORY_COLOR = '#6c757d'


def normalize_category_color(value):
    """Category colors end up in style attributes and chart JS; only allow #rrggbb."""
    value = (value or '').strip()
    return value if CATEGORY_COLOR_RE.match(value) else DEFAULT_CATEGORY_COLOR


# What kind of spending an expense category is (categories.expense_group, NULL until
# you pick one). Income splits into these groups plus what was saved. The colours
# pass the colour-blind checks as neighbours on one bar, in this order.
EXPENSE_GROUPS = {
    'fixed': {'label': 'Fixed', 'color': '#2a78d6',
              'hint': 'The same every month: rent or mortgage, insurance, subscriptions'},
    'optimizable': {'label': 'Optimizable', 'color': '#eb6834',
                    'hint': 'Needed: can be trimmed, not cut to zero (groceries, utilities)'},
    'discretionary': {'label': 'Discretionary', 'color': '#6250d6',
                      'hint': 'Can be cut from one day to the next: going out, clothes'},
    'extraordinary': {'label': 'Extraordinary', 'color': '#e87ba4',
                      'hint': 'One-off big spending: a house, a car'},
}
# Spending in no group: categories without one, and uncategorized transactions.
UNCLASSIFIED_SPENDING = {'label': 'Not classified', 'color': '#adb5bd',
                         'hint': 'Categories without a group, and uncategorized transactions'}
SAVED_COLOR = '#008300'
# Spending that goes on when you cut everything you can: liquidity in months of it.
ESSENTIAL_EXPENSE_GROUPS = ('fixed', 'optimizable')


def normalize_expense_group(category_type, value):
    """An expense category's group key, or None (no group, or not an expense category)."""
    value = (value or '').strip().lower()
    return value if category_type == 'expense' and value in EXPENSE_GROUPS else None

DEFAULT_BASE_CURRENCY = 'EUR'
# Bank-statement drop folders live in <DATA_DIR>/raw/<bank>/ (Docker: on the /data volume).
DATA_DIR = os.environ.get('DATA_DIR', 'data')
RAW_DATA_DIR = os.path.join(DATA_DIR, 'raw')
ECB_RATES_URL = 'https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml'
SUPPORTED_CURRENCIES = {'EUR', 'USD', 'GBP', 'CAD', 'AUD', 'JPY', 'CHF', 'SEK', 'NOK', 'DKK', 'MXN'}
INVESTMENT_ASSET_CLASSES = (
    'ETF',
    'IF',
    'Fixed Income Fund',
    'Private Equity Fund',
    'Mintos Lending',
    'Money Market Fund',
    'Cash',
)
# Classes whose value moves through manual/imported "evolution" valuations rather
# than market prices; their returns are read from investment_valuations.
VALUATION_TRACKED_CLASSES = ('Mintos Lending', 'Fixed Income Fund', 'Money Market Fund')
# Held as one total value (quantity 1, current_price = value, avg_cost = money put
# in): deposits and withdrawals move money in and out, evolutions set the value.
TOTAL_VALUE_CLASSES = ('Mintos Lending', 'Money Market Fund')
# Holdings that are cash you can take out any day: the overview counts them as
# liquidity too (net worth once), and they stay investments on the Investments page.
LIQUID_ASSET_CLASSES = ('Money Market Fund',)
# Note on the duplicate 'dividend' operations older versions wrote per valuation
# (removed by migrate_drop_synthetic_return_ops).
SYNTHETIC_RETURN_NOTE_PREFIX = 'Auto return from valuation'
INVESTMENT_INCOME_PROFILES = ('fixed', 'variable')
INVESTMENT_MARKET_SYNCABLE_CLASSES = ('ETF', 'IF', 'Fixed Income Fund', 'Private Equity Fund')
# The Revolut money-market fund's name on transfers in and out of its pocket
# (Spanish and English app).
REVOLUT_FUND_POCKET_NAMES = ('Fondos Monetarios Flexibles', 'Flexible Cash Funds')
BANK_IMPORT_SOURCES = {
    'revolut': {
        'label': 'Revolut',
        'folder': os.path.join(RAW_DATA_DIR, 'revolut'),
        'extensions': ('.csv',),
        'multi_currency': True,
        'investments': True,
        'investments_default': False,
        'investments_label': 'Money-market fund pockets become deposits and withdrawals of a '
                             '"Fondos Monetarios Flexibles" holding per currency, valued at Revolut\'s balance',
        # The Iberia Cards bill is debited from Revolut EUR; without this the
        # charges (imported from the statements) would be double-counted.
        # Money sent to MyInvestor is an internal transfer.
        'default_transfer_patterns': ['Iberia Cards', 'MyInvestor'],
        # Its credit card can be mapped to an account of its own (see parse_revolut_csv).
        'credit_card': True,
    },
    'trade_republic': {
        'label': 'Trade Republic',
        'folder': os.path.join(RAW_DATA_DIR, 'trade_republic'),
        'extensions': ('.csv',),
        'multi_currency': False,
        'investments': True,
    },
    'edenred_restaurant': {
        'label': 'Edenred Restaurante',
        'folder': os.path.join(RAW_DATA_DIR, 'edenred'),
        'extensions': ('.xlsx',),
        'multi_currency': False,
        'investments': False,
        # Restaurant-card spending is food; mobility-card spending is transport.
        # Auto-applied to expense rows (matched by category name) unless a user
        # rule already categorises the row.
        'default_category': 'Restaurantes',
    },
    'edenred_mobility': {
        'label': 'Edenred Movilidad',
        'folder': os.path.join(RAW_DATA_DIR, 'edenred'),
        'extensions': ('.xlsx',),
        'multi_currency': False,
        'investments': False,
        'default_category': 'Transporte',
    },
    # Open banking (Enable Banking, see sync_connectors.py): the Sync page
    # fetches transactions into DATA_DIR/raw/<source>/. Rows are mapped to app
    # accounts per bank account (IBAN) through the multi-currency mapping.
    'bankinter': {
        'label': 'Bankinter',
        'folder': os.path.join(RAW_DATA_DIR, 'bankinter'),
        'extensions': ('.csv',),
        'multi_currency': True,
        'investments': False,
        'open_banking': {'aspsp': 'Bankinter', 'country': 'ES', 'id_prefix': 'bki'},
    },
    'ing': {
        'label': 'ING',
        'folder': os.path.join(RAW_DATA_DIR, 'ing'),
        'extensions': ('.csv',),
        'multi_currency': True,
        'investments': False,
        'open_banking': {'aspsp': 'ING', 'country': 'ES', 'id_prefix': 'ing'},
    },
    # Revolut's current accounts through Enable Banking, so they sync unattended.
    # From its cut-over date (the bank import's from-date, set on the first import
    # to the newest wallet-sync row) the wallet cURL only adds the fund pockets.
    'revolut_bank': {
        'label': 'Revolut (bank feed)',
        'folder': os.path.join(RAW_DATA_DIR, 'revolut_bank'),
        'extensions': ('.csv',),
        'multi_currency': True,
        'investments': True,
        'investments_label': 'Transfers to and from the money-market fund become deposits and withdrawals '
                             'of its "Fondos Monetarios Flexibles" holding (a wallet cURL sync adds its value)',
        # Currency exchanges arrive as plain text here (the wallet sync types them).
        'default_transfer_patterns': [*REVOLUT_FUND_POCKET_NAMES, 'Exchanged to', 'Exchanged from',
                                      'investment account', 'Iberia Cards', 'MyInvestor'],
        # One IBAN for every currency account: they're told apart by currency.
        'open_banking': {'aspsp': 'Revolut', 'country': 'ES', 'id_prefix': 'rvb', 'key_by_currency': True},
    },
    # Archived: no longer used, but their historic exports (some can't be
    # downloaded again) stay importable, e.g. after rebuilding the database.
    # Hidden from the Sync page.
    'b100': {
        'label': 'B100',
        'folder': os.path.join(RAW_DATA_DIR, 'B100'),
        'extensions': ('.csv',),
        'multi_currency': False,
        'investments': False,
        'archived': True,
    },
    'iberia_cards': {
        'label': 'Iberia Cards',
        'folder': os.path.join(RAW_DATA_DIR, 'iberia_cards'),
        'extensions': ('.xlsx',),
        'multi_currency': False,
        'investments': False,
        'archived': True,
    },
    'myinvestor': {
        'label': 'MyInvestor',
        'folder': os.path.join(RAW_DATA_DIR, 'myinvestor'),
        'extensions': ('.csv',),
        'multi_currency': False,
        'investments': False,
        'archived': True,
    },
}
# With the card mapped to an account of its own (the import setting
# credit_account_id), the card pocket's rows are booked there instead (its
# purchases, which the Sync page fetches on their own) and a repayment is a
# transfer into that account. Without one:
# A Revolut credit card repayment, booked as the card's spending (its purchases
# are not in the export).
REVOLUT_CREDIT_REPAYMENT_TEXT = 'Revolut credit card repayment'
# A fund pocket's own feed (not the wallet's) lists each day's return as a row in
# the pocket with no other leg. It is return, not money put in: it only moves the
# holding's value (the pocket's balance on that row).
REVOLUT_FUND_RETURN_PREFIXES = ('Interest earned',)
# A refund is booked as income carrying the category of the purchase it reverses,
# so the two cancel in that category's spending (refunded_purchase_category). Revolut
# names the purchase in the refund's description ("Refund from <the purchase's>").
REVOLUT_REFUND_TYPES = ('CARD_REFUND', 'REFUND')
REVOLUT_REFUND_PREFIX = 'Refund from '
REFUND_PURCHASE_WINDOW_DAYS = 120
# Moves between a savings pocket and Revolut's internal wallet that buys and sells
# the fund's units ("Savings vault topup prefunding wallet" / "... withdrawal from
# prefunding wallet"): the fund's own side of a move whose pocket legs are already
# there, so neither cash nor a deposit.
REVOLUT_FUND_INTERNAL_TEXT = 'prefunding wallet'
# Holding a Revolut money-market fund pocket (account_type SAVINGS_EXTERNAL) is
# imported into, one per currency, when the Revolut import creates investments.
REVOLUT_FUND_HOLDING_NAME = 'Fondos Monetarios Flexibles {currency}'
TRADE_REPUBLIC_INCOME_TYPES = {
    'TRANSFER_INBOUND',
    'TRANSFER_INSTANT_INBOUND',
    'INTEREST_PAYMENT',
    'BENEFITS_SAVEBACK',
}
TRADE_REPUBLIC_TRADE_TYPES = {'BUY', 'SELL', 'PRIVATE_MARKET_BUY'}
# Legs of a fund switch inside TR (written by the pytr sync): units of one fund
# exchanged for another, no cash. They may name the fund without its ISIN.
TRADE_REPUBLIC_SWITCH_TYPES = {'SWITCH_OUT', 'SWITCH_IN'}
# Cash income that is also an investment return: booked as a dividend on one
# 'Cash' holding per investment account, so it shows in the portfolio return.
TRADE_REPUBLIC_RETURN_TYPES = {'INTEREST_PAYMENT', 'BENEFITS_SAVEBACK'}
TRADE_REPUBLIC_RETURNS_HOLDING = 'Trade Republic interest & Saveback'
TRADE_REPUBLIC_ASSET_CLASS_MAP = {
    'MUTUAL_FUND': 'IF',
    'PRIVATE_FUND': 'Private Equity Fund',
}
# Mintos statements (data/raw/mintos/*.xlsx) are imported into the single
# 'Mintos Lending' holding: external deposits and withdrawals move the cost basis,
# and the current total value (deposits - withdrawals + net earnings) is booked via
# an evolution valuation.
MINTOS_FOLDER = os.path.join(RAW_DATA_DIR, 'mintos')
MINTOS_EXTENSIONS = ('.xlsx',)
MINTOS_DEPOSIT_TYPES = {'deposits', 'investors card deposits'}
MINTOS_WITHDRAWAL_TYPES = {'withdrawal'}
MINTOS_INTERNAL_TYPES = {
    'investment',
    'secondary market transactions (buy)',
    'principal received',
    'principal received from loan repurchase',
}
# Bonuses are money Mintos adds, not money put in: part of the return.
MINTOS_EARNING_TYPES = {
    'interest received',
    'interest received from loan repurchase',
    'interest received from pending payments',
    'late fees received',
    'bonus',
}
MINTOS_COST_TYPES = {'tax withholding', 'mintos core fee'}
STOOQ_QUOTE_URL = 'https://stooq.com/q/l/?s={symbol}&f=sd2t2ohlcv&h&e=csv'
YAHOO_CHART_URL = 'https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range=5d'
YAHOO_CHART_URL_ALT = 'https://query2.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range=5d'
YAHOO_SEARCH_URL = 'https://query1.finance.yahoo.com/v1/finance/search?q={query}&quotesCount=10&newsCount=0'
YAHOO_SEARCH_URL_ALT = 'https://query2.finance.yahoo.com/v1/finance/search?q={query}&quotesCount=10&newsCount=0'
HTTP_BROWSER_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
    'Accept': 'application/json,text/plain,*/*',
    'Accept-Language': 'en-US,en;q=0.9',
    'Cache-Control': 'no-cache',
    'Pragma': 'no-cache',
}
MARKET_QUOTE_CACHE_TTL_SECONDS = 15 * 60
YAHOO_SYMBOL_CACHE_TTL_SECONDS = 24 * 60 * 60
DECIMAL_QUANTITY_PLACES = Decimal('0.00000001')
DECIMAL_MONEY_PLACES = Decimal('0.00000001')
FRACTIONAL_TOLERANCE = Decimal('0.00000001')
QUOTE_SUFFIX_CURRENCY_MAP = {
    'US': 'USD',
    'DE': 'EUR',
    'F': 'EUR',
    'PA': 'EUR',
    'AS': 'EUR',
    'BR': 'EUR',
    'MI': 'EUR',
    'L': 'GBP',
    'SW': 'CHF',
    'TO': 'CAD',
    'V': 'CAD',
    'AX': 'AUD',
    'T': 'JPY',
}
SYMBOL_BY_CURRENCY = {
    'EUR': '€',
    'USD': '$',
    'GBP': '£',
    'JPY': '¥',
    'CAD': 'C$',
    'AUD': 'A$',
    'CHF': 'CHF',
    'SEK': 'kr',
    'NOK': 'kr',
    'DKK': 'kr',
    'MXN': 'MX$',
}

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'

MARKET_QUOTE_CACHE = {}
YAHOO_SYMBOL_CACHE = {}


def normalize_currency(currency):
    normalized = (currency or '').strip().upper()
    if not normalized:
        return DEFAULT_BASE_CURRENCY
    return normalized


def round_money(amount):
    """Amount rounded to cents; adding 0.0 turns -0.0 into 0.0, so it never shows as -0.00."""
    return round(float(amount or 0), 2) + 0.0


def format_amount(amount):
    return f"{round_money(amount):,.2f}"


def format_currency(amount, currency):
    normalized = normalize_currency(currency)
    symbol = SYMBOL_BY_CURRENCY.get(normalized, normalized)
    return f"{symbol}{format_amount(amount)}"


def balance_class(amount):
    """Green above zero, red below, plain text at 0.00."""
    value = round_money(amount)
    return 'text-success' if value > 0 else 'text-danger' if value < 0 else ''


app.jinja_env.globals['format_currency'] = format_currency
app.jinja_env.globals['format_amount'] = format_amount
app.jinja_env.globals['balance_class'] = balance_class
app.jinja_env.globals['expense_groups'] = EXPENSE_GROUPS
app.jinja_env.globals['saved_color'] = SAVED_COLOR
# Colours for chart series that have none of their own (asset classes, holdings).
app.jinja_env.globals['chart_palette'] = [
    '#3498db', '#27ae60', '#f39c12', '#9b59b6', '#1abc9c', '#e67e22', '#34495e', '#e84393', '#16a085', '#7f8c8d',
]

# Database helper functions
def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(app.config['DATABASE'])
        g.db.row_factory = sqlite3.Row
        # Deleted rows are overwritten instead of lingering in free pages (and backups).
        g.db.execute('PRAGMA secure_delete = ON')
    return g.db


@app.teardown_appcontext
def close_db(exception):
    db = g.pop('db', None)
    if db is not None:
        db.close()


def init_db():
    db = get_db()
    db.executescript('''
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            account_type TEXT NOT NULL,
            balance REAL DEFAULT 0,
            currency TEXT DEFAULT 'USD',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users (id)
        );

        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            category_type TEXT NOT NULL,
            icon TEXT DEFAULT '📁',
            color TEXT DEFAULT '#6c757d',
            FOREIGN KEY (user_id) REFERENCES users (id)
        );

        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            account_id INTEGER NOT NULL,
            category_id INTEGER,
            transaction_type TEXT NOT NULL,
            amount REAL NOT NULL,
            description TEXT,
            payee TEXT,
            date DATE NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users (id),
            FOREIGN KEY (account_id) REFERENCES accounts (id),
            FOREIGN KEY (category_id) REFERENCES categories (id)
        );

        CREATE TABLE IF NOT EXISTS budgets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            category_id INTEGER NOT NULL,
            amount REAL NOT NULL,
            period TEXT DEFAULT 'monthly',
            start_date DATE,
            FOREIGN KEY (user_id) REFERENCES users (id),
            FOREIGN KEY (category_id) REFERENCES categories (id)
        );

        CREATE TABLE IF NOT EXISTS category_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            category_id INTEGER NOT NULL,
            pattern TEXT NOT NULL,
            match_field TEXT DEFAULT 'description',
            is_regex INTEGER DEFAULT 0,
            priority INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users (id),
            FOREIGN KEY (category_id) REFERENCES categories (id)
        );

        CREATE TABLE IF NOT EXISTS exchange_rates (
            from_currency TEXT NOT NULL,
            to_currency TEXT NOT NULL,
            rate REAL NOT NULL,
            provider TEXT DEFAULT 'ecb',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (from_currency, to_currency)
        );

        CREATE TABLE IF NOT EXISTS investment_holdings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            account_id INTEGER NOT NULL,
            asset_name TEXT NOT NULL,
            ticker TEXT,
            isin TEXT,
            asset_class TEXT NOT NULL,
            currency TEXT DEFAULT 'EUR',
            quantity REAL NOT NULL DEFAULT 0,
            avg_cost REAL NOT NULL DEFAULT 0,
            current_price REAL NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users (id),
            FOREIGN KEY (account_id) REFERENCES accounts (id)
        );

        CREATE TABLE IF NOT EXISTS investment_operations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            account_id INTEGER NOT NULL,
            holding_id INTEGER,
            operation_type TEXT NOT NULL,
            quantity REAL,
            price_per_unit REAL,
            amount REAL NOT NULL,
            currency TEXT DEFAULT 'USD',
            is_reinvested INTEGER DEFAULT 0,
            realized_gain REAL,
            note TEXT,
            operation_date DATE NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users (id),
            FOREIGN KEY (account_id) REFERENCES accounts (id),
            FOREIGN KEY (holding_id) REFERENCES investment_holdings (id)
        );

        CREATE TABLE IF NOT EXISTS investment_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            snapshot_date DATE NOT NULL,
            total_value REAL NOT NULL,
            currency TEXT DEFAULT 'USD',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users (id)
        );

        CREATE TABLE IF NOT EXISTS investment_valuations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            holding_id INTEGER NOT NULL,
            valuation_date DATE NOT NULL,
            total_value REAL NOT NULL,
            currency TEXT DEFAULT 'USD',
            return_pct REAL,
            return_amount REAL,
            note TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users (id),
            FOREIGN KEY (holding_id) REFERENCES investment_holdings (id)
        );

        CREATE TABLE IF NOT EXISTS portfolio_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            snapshot_date DATE NOT NULL,
            total_value REAL NOT NULL,
            invested_value REAL NOT NULL,
            currency TEXT NOT NULL,
            UNIQUE (user_id, snapshot_date),
            FOREIGN KEY (user_id) REFERENCES users (id)
        );

        CREATE TABLE IF NOT EXISTS market_symbol_cache (
            identifier TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            source TEXT DEFAULT 'yahoo',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS user_settings (
            user_id INTEGER NOT NULL,
            setting_key TEXT NOT NULL,
            value_json TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, setting_key),
            FOREIGN KEY (user_id) REFERENCES users (id)
        );
    ''')
    db.commit()
    run_migrations(db)


# ---------------------------------------------------------------------------
# Schema migrations. PRAGMA user_version records how many have run; to change
# the schema of existing databases, append a function to MIGRATIONS (never edit
# or reorder the ones already there).
# ---------------------------------------------------------------------------

def add_column_if_missing(db, table, column, definition):
    columns = {row['name'] for row in db.execute(f'PRAGMA table_info({table})').fetchall()}
    if column in columns:
        return
    try:
        db.execute(f'ALTER TABLE {table} ADD COLUMN {column} {definition}')
    except sqlite3.OperationalError as exc:
        # Another worker may have added it between the check and the ALTER.
        if 'duplicate column' not in str(exc).lower():
            raise


def migrate_add_late_columns(db):
    """Columns added after the first release (previously ad-hoc checks in init_db)."""
    add_column_if_missing(db, 'transactions', 'id_transaction', 'TEXT')
    add_column_if_missing(db, 'users', 'base_currency', f"TEXT DEFAULT '{DEFAULT_BASE_CURRENCY}'")
    add_column_if_missing(db, 'accounts', 'income_profile', 'TEXT')
    add_column_if_missing(db, 'accounts', 'is_investment_dashboard', 'INTEGER DEFAULT 0')
    add_column_if_missing(db, 'investment_holdings', 'isin', 'TEXT')
    # External reference used by bank imports to make operation creation idempotent.
    add_column_if_missing(db, 'investment_operations', 'id_transaction', 'TEXT')


def migrate_add_indexes(db):
    for statement in (
        'CREATE INDEX IF NOT EXISTS idx_transactions_user_ext ON transactions (user_id, id_transaction)',
        'CREATE INDEX IF NOT EXISTS idx_transactions_user_date ON transactions (user_id, date)',
        'CREATE INDEX IF NOT EXISTS idx_transactions_account ON transactions (account_id)',
        'CREATE INDEX IF NOT EXISTS idx_investment_operations_holding ON investment_operations (holding_id)',
    ):
        db.execute(statement)


def migrate_drop_synthetic_return_ops(db):
    """Evolution returns live in investment_valuations.return_amount. Older code also
    wrote a matching 'dividend' operation for each one, double-counting the return."""
    db.execute(
        f"""DELETE FROM investment_operations
           WHERE operation_type = 'dividend' AND note LIKE '{SYNTHETIC_RETURN_NOTE_PREFIX}%'"""
    )


def migrate_external_ids_for_manual_rows(db):
    """Give every transaction an external id so backups round-trip: manual rows
    used to export without one, so restoring duplicated them and two identical
    manual entries collapsed into one. A trigger covers rows inserted later."""
    db.execute(
        """UPDATE transactions SET id_transaction = 'manual_' || lower(hex(randomblob(8)))
           WHERE id_transaction IS NULL OR id_transaction = ''"""
    )
    db.execute(
        """CREATE TRIGGER IF NOT EXISTS trg_transactions_external_id
           AFTER INSERT ON transactions
           WHEN NEW.id_transaction IS NULL OR NEW.id_transaction = ''
           BEGIN
               UPDATE transactions SET id_transaction = 'manual_' || lower(hex(randomblob(8)))
               WHERE id = NEW.id;
           END"""
    )


def migrate_add_session_tokens(db):
    """Per-user token stored in the session cookie; rotating it (logout,
    password change) invalidates every copy of older cookies."""
    add_column_if_missing(db, 'users', 'session_token', 'TEXT')


def migrate_normalize_category_colors(db):
    """Colors saved before #rrggbb validation existed are rendered into style attributes."""
    for row in db.execute('SELECT id, color FROM categories').fetchall():
        color = normalize_category_color(row['color'])
        if color != row['color']:
            db.execute('UPDATE categories SET color = ? WHERE id = ?', (color, row['id']))


def migrate_opening_balances_and_transfer_legs(db):
    """Balances become opening_balance + income - expense + transfers, where a
    transfer's amount is signed (+ into the account, - out of it) and the two legs
    of a transfer between own accounts point at each other via transfer_peer_id.

    The synthetic rows older code wrote to fake a starting balance (an 'Opening
    Balance' income/expense at account creation, 'Balance Adjustment' rows from the
    edit form) are folded into opening_balance, so they stop counting as income or
    expense in reports. Old transfer rows stay positive: their direction was never
    stored, and re-importing the bank statements restores it."""
    add_column_if_missing(db, 'accounts', 'opening_balance', 'REAL NOT NULL DEFAULT 0')
    add_column_if_missing(db, 'transactions', 'transfer_peer_id', 'INTEGER')
    synthetic_rows = db.execute(
        """SELECT t.id, t.account_id, t.transaction_type, t.amount, t.description, a.balance
           FROM transactions t JOIN accounts a ON a.id = t.account_id
           WHERE t.transaction_type IN ('income', 'expense')
             AND ((t.description = 'Opening Balance' AND t.category_id IS NULL
                   AND COALESCE(t.payee, '') = '')
                  OR (t.description = 'Balance Adjustment' AND t.payee = 'System Adjustment'))"""
    ).fetchall()
    for row in synthetic_rows:
        signed = row['amount'] if row['transaction_type'] == 'income' else -row['amount']
        # The account form stored the same initial balance in accounts.balance: only
        # fold an 'Opening Balance' row that matches it (anything else is a real row).
        if row['description'] == 'Opening Balance' and abs((row['balance'] or 0) - signed) > 0.005:
            continue
        db.execute(
            'UPDATE accounts SET opening_balance = opening_balance + ? WHERE id = ?',
            (signed, row['account_id']),
        )
        db.execute('DELETE FROM transactions WHERE id = ?', (row['id'],))


def migrate_clear_none_text(db):
    """Edit forms rendered an empty (NULL) field as the text "None", and saving
    stored it: payee and description as "None", ticker and ISIN upper-cased to "NONE"."""
    db.execute("UPDATE investment_holdings SET isin = '' WHERE isin = 'NONE'")
    db.execute("UPDATE investment_holdings SET ticker = '' WHERE ticker = 'NONE'")
    db.execute("UPDATE transactions SET payee = '' WHERE payee = 'None'")
    db.execute("UPDATE transactions SET description = '' WHERE description = 'None'")


def migrate_link_cash_holdings(db):
    """A holding can mirror a cash account (a 3% current account, a broker's cash):
    its value is the account's balance and its return the interest booked there,
    in linked_category_id (and its own dividend operations)."""
    add_column_if_missing(db, 'investment_holdings', 'linked_account_id', 'INTEGER')
    add_column_if_missing(db, 'investment_holdings', 'linked_category_id', 'INTEGER')


def migrate_hide_archived_accounts(db):
    """Accounts can be hidden from the dashboard; hide the ones of the archived
    bank sources (B100, Iberia Cards, MyInvestor), which are no longer used."""
    add_column_if_missing(db, 'accounts', 'hidden_from_dashboard', 'INTEGER DEFAULT 0')
    for name in ('B100', 'Iberia Cards', 'MyInvestor'):
        db.execute('UPDATE accounts SET hidden_from_dashboard = 1 WHERE lower(name) = lower(?)', (name,))


def migrate_rule_amount_limits(db):
    """Category rules can be limited to an amount range (absolute value, account currency)."""
    add_column_if_missing(db, 'category_rules', 'min_amount', 'REAL')
    add_column_if_missing(db, 'category_rules', 'max_amount', 'REAL')


def migrate_category_expense_groups(db):
    """Expense categories can be filed as fixed, optimizable, discretionary or
    extraordinary spending (EXPENSE_GROUPS); existing ones start without a group."""
    add_column_if_missing(db, 'categories', 'expense_group', 'TEXT')


MIGRATIONS = [
    migrate_add_late_columns,
    migrate_add_indexes,
    migrate_drop_synthetic_return_ops,
    migrate_external_ids_for_manual_rows,
    migrate_add_session_tokens,
    migrate_normalize_category_colors,
    migrate_opening_balances_and_transfer_legs,
    migrate_clear_none_text,
    migrate_link_cash_holdings,
    migrate_hide_archived_accounts,
    migrate_rule_amount_limits,
    migrate_category_expense_groups,
]


def run_migrations(db):
    if db.execute('PRAGMA user_version').fetchone()[0] >= len(MIGRATIONS):
        return
    db.commit()
    for number, migration in enumerate(MIGRATIONS, start=1):
        # Two gunicorn workers start together: take the write lock, then read the
        # version again, so no migration runs twice (migration 7 would add the
        # folded opening balances a second time). A failure leaves no half-done
        # migration and the version unchanged.
        db.execute('BEGIN IMMEDIATE')
        try:
            if db.execute('PRAGMA user_version').fetchone()[0] >= number:
                db.rollback()
                continue
            migration(db)
            db.execute(f'PRAGMA user_version = {number}')
            db.commit()
        except BaseException:
            db.rollback()
            raise


def get_user_base_currency(user_id):
    db = get_db()
    row = db.execute(
        'SELECT COALESCE(base_currency, ?) AS base_currency FROM users WHERE id = ?',
        (DEFAULT_BASE_CURRENCY, user_id),
    ).fetchone()
    if not row:
        return DEFAULT_BASE_CURRENCY
    return normalize_currency(row['base_currency'])


def current_user_base_currency():
    if has_app_context() and current_user and current_user.is_authenticated:
        return get_user_base_currency(current_user.id)
    return DEFAULT_BASE_CURRENCY


app.jinja_env.globals['user_base_currency'] = current_user_base_currency
app.jinja_env.globals['supported_currencies'] = sorted(SUPPORTED_CURRENCIES)


def get_user_setting(db, user_id, key, default=None):
    row = db.execute(
        'SELECT value_json FROM user_settings WHERE user_id = ? AND setting_key = ?',
        (user_id, key),
    ).fetchone()
    if not row:
        return default
    try:
        return json.loads(row['value_json'])
    except (TypeError, ValueError):
        return default


def set_user_setting(db, user_id, key, value):
    db.execute(
        '''INSERT INTO user_settings (user_id, setting_key, value_json)
           VALUES (?, ?, ?)
           ON CONFLICT(user_id, setting_key)
           DO UPDATE SET value_json = excluded.value_json, updated_at = CURRENT_TIMESTAMP''',
        (user_id, key, json.dumps(value)),
    )


HTTP_MAX_RESPONSE_BYTES = 5 * 1024 * 1024


class HttpsOnlyRedirectHandler(urllib_request.HTTPRedirectHandler):
    """Price and rate lookups must stay on HTTPS, even across redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != 'https':
            raise HTTPError(newurl, code, 'Refusing a redirect away from HTTPS', headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def https_context():
    """The system's root certificates plus certifi's (Mozilla's): uv's Python reads
    /etc/ssl/cert.pem on macOS, which lacks newer roots such as the ECB's."""
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=certifi.where())
    return context


HTTPS_OPENER = urllib_request.build_opener(
    HttpsOnlyRedirectHandler, urllib_request.HTTPSHandler(context=https_context()))


def fetch_url_bytes(url_or_request):
    url = url_or_request.full_url if isinstance(url_or_request, urllib_request.Request) else url_or_request
    if urlsplit(url).scheme != 'https':
        raise ValueError(f'Refusing a non-HTTPS request to {url}')
    with HTTPS_OPENER.open(url_or_request, timeout=8) as response:
        payload = response.read(HTTP_MAX_RESPONSE_BYTES + 1)
    if len(payload) > HTTP_MAX_RESPONSE_BYTES:
        raise ValueError('Response too large')
    return payload


def fetch_ecb_rates_for_base(base_currency):
    base_currency = normalize_currency(base_currency)
    xml_content = fetch_url_bytes(ECB_RATES_URL)

    root = ET.fromstring(xml_content)
    cube_nodes = root.findall('.//{*}Cube[@currency][@rate]')

    eur_pairs = {'EUR': 1.0}
    for node in cube_nodes:
        code = normalize_currency(node.attrib.get('currency'))
        try:
            eur_pairs[code] = float(node.attrib.get('rate'))
        except (TypeError, ValueError):
            continue

    if base_currency not in eur_pairs:
        raise ValueError(f'Missing ECB rate for base currency {base_currency}')

    base_vs_eur = eur_pairs[base_currency]
    rates = {}
    for from_currency, eur_vs_from in eur_pairs.items():
        if from_currency == base_currency:
            rates[from_currency] = 1.0
        else:
            rates[from_currency] = base_vs_eur / eur_vs_from

    return rates


RATE_SYNC_RETRY_SECONDS = 3600
_last_rate_sync_attempt = {}


def ensure_daily_rates(db, base_currency):
    base_currency = normalize_currency(base_currency)

    # updated_at is CURRENT_TIMESTAMP (UTC), so compare against SQLite's UTC date too.
    # Only ECB rows count: a rate entered by hand today must not skip the day's sync.
    has_today_rates = db.execute(
        '''SELECT 1 FROM exchange_rates
           WHERE to_currency = ? AND provider = 'ecb' AND date(updated_at) = date('now')
           LIMIT 1''',
        (base_currency,),
    ).fetchone()
    if has_today_rates:
        return

    # When offline, don't stall every page on the ECB timeout: retry hourly.
    now = datetime.now().timestamp()
    if now - _last_rate_sync_attempt.get(base_currency, 0) < RATE_SYNC_RETRY_SECONDS:
        return
    _last_rate_sync_attempt[base_currency] = now

    try:
        sync_rates_for_base(db, base_currency)
        db.commit()
    except Exception:
        db.rollback()


def sync_rates_for_base(db, base_currency, rates=None):
    base_currency = normalize_currency(base_currency)
    if rates is None:
        rates = fetch_ecb_rates_for_base(base_currency)
    upserted = 0

    for from_currency, rate in rates.items():
        cursor = db.execute(
            # A rate set by hand under Options stays until it is changed by hand.
            '''INSERT INTO exchange_rates (from_currency, to_currency, rate, provider, updated_at)
               VALUES (?, ?, ?, 'ecb', CURRENT_TIMESTAMP)
               ON CONFLICT(from_currency, to_currency)
               DO UPDATE SET rate = excluded.rate, provider = excluded.provider, updated_at = CURRENT_TIMESTAMP
               WHERE COALESCE(exchange_rates.provider, '') != 'manual' ''',
            (from_currency, base_currency, rate),
        )
        upserted += cursor.rowcount  # 0 for a manual rate left in place

    invalidate_rate_cache()
    return upserted


def load_rate_table(db):
    """All stored rates as {(from, to): rate}, read once per request."""
    if has_app_context() and 'fx_rates' in g:
        return g.fx_rates
    table = {
        (row['from_currency'], row['to_currency']): float(row['rate'])
        for row in db.execute('SELECT from_currency, to_currency, rate FROM exchange_rates WHERE rate > 0')
    }
    if has_app_context():
        g.fx_rates = table
    return table


def invalidate_rate_cache():
    if has_app_context():
        g.pop('fx_rates', None)


def get_conversion_rate(db, from_currency, to_currency):
    from_currency = normalize_currency(from_currency)
    to_currency = normalize_currency(to_currency)

    if from_currency == to_currency:
        return 1.0

    rates = load_rate_table(db)
    if (from_currency, to_currency) in rates:
        return rates[(from_currency, to_currency)]
    if (to_currency, from_currency) in rates:
        return 1.0 / rates[(to_currency, from_currency)]

    # Rates are stored as X -> base currency; cross two of them through that base.
    for (source, pivot), rate in rates.items():
        if source == from_currency and (to_currency, pivot) in rates:
            return rate / rates[(to_currency, pivot)]

    return None


def required_conversion_rate(db, from_currency, to_currency):
    """Rate for booking money across currencies (a transfer, a trade). Unlike
    convert_amount, a missing rate is refused rather than taken as 1:1, because
    the result is stored, not just displayed."""
    if normalize_currency(from_currency) == normalize_currency(to_currency):
        return 1.0
    ensure_daily_rates(db, get_user_base_currency(current_user.id))
    rate = get_conversion_rate(db, from_currency, to_currency)
    if rate is None:
        raise FormInputError(
            f'No {normalize_currency(from_currency)} -> {normalize_currency(to_currency)} exchange rate yet. '
            'Enter the converted amount yourself or add the rate under Options.'
        )
    return rate


def convert_amount(db, amount, from_currency, to_currency):
    rate = get_conversion_rate(db, from_currency, to_currency)
    if rate is None:
        # Shown unconverted; base.html warns about it instead of failing silently.
        if has_app_context():
            g.setdefault('missing_rates', set()).add(
                (normalize_currency(from_currency), normalize_currency(to_currency))
            )
        return float(amount)
    return float(amount) * rate


def normalize_ticker_symbol(ticker):
    return (ticker or '').strip().upper().replace(' ', '')


def normalize_isin(isin):
    return (isin or '').strip().upper().replace(' ', '')


def is_isin(value):
    normalized = normalize_isin(value)
    return bool(re.fullmatch(r'[A-Z]{2}[A-Z0-9]{10}', normalized))


def normalize_market_identifier(identifier):
    return (identifier or '').strip().upper().replace(' ', '')


def get_cached_item(cache_store, key, ttl_seconds):
    entry = cache_store.get(key)
    if not entry:
        return None
    if (datetime.now() - entry['timestamp']).total_seconds() > ttl_seconds:
        cache_store.pop(key, None)
        return None
    return entry['value']


def set_cached_item(cache_store, key, value):
    cache_store[key] = {
        'timestamp': datetime.now(),
        'value': value,
    }


def parse_db_timestamp(timestamp_text):
    if not timestamp_text:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M:%S.%f'):
        try:
            return datetime.strptime(timestamp_text, fmt)
        except ValueError:
            continue
    return None


def get_persisted_symbol(identifier, ttl_seconds):
    if not has_app_context():
        return None

    db = get_db()
    row = db.execute(
        'SELECT symbol, updated_at FROM market_symbol_cache WHERE identifier = ?',
        (identifier,),
    ).fetchone()
    if not row:
        return None

    updated_at = parse_db_timestamp(row['updated_at'])
    if not updated_at:
        return normalize_ticker_symbol(row['symbol'])

    if (datetime.now() - updated_at).total_seconds() > ttl_seconds:
        db.execute('DELETE FROM market_symbol_cache WHERE identifier = ?', (identifier,))
        db.commit()
        return None

    return normalize_ticker_symbol(row['symbol'])


def persist_symbol(identifier, symbol, source='yahoo'):
    if not has_app_context():
        return

    db = get_db()
    db.execute(
        '''INSERT INTO market_symbol_cache (identifier, symbol, source, updated_at)
           VALUES (?, ?, ?, CURRENT_TIMESTAMP)
           ON CONFLICT(identifier)
           DO UPDATE SET symbol = excluded.symbol,
                         source = excluded.source,
                         updated_at = CURRENT_TIMESTAMP''',
        (identifier, symbol, source),
    )
    db.commit()


def fetch_json_with_headers(url):
    request_obj = urllib_request.Request(url, headers=HTTP_BROWSER_HEADERS)
    return json.loads(fetch_url_bytes(request_obj).decode('utf-8'))


def fetch_text_with_headers(url):
    request_obj = urllib_request.Request(url, headers=HTTP_BROWSER_HEADERS)
    return fetch_url_bytes(request_obj).decode('utf-8', errors='ignore')


def infer_quote_currency_from_ticker(ticker):
    normalized = normalize_ticker_symbol(ticker)
    if '.' not in normalized:
        return None
    suffix = normalized.split('.')[-1]
    return QUOTE_SUFFIX_CURRENCY_MAP.get(suffix)


def infer_quote_currency_from_stooq_source(source_label):
    if not source_label or '(' not in source_label or ')' not in source_label:
        return None
    symbol = source_label.split('(', 1)[1].split(')', 1)[0]
    return infer_quote_currency_from_ticker(symbol)


def resolve_holding_market_identifiers(holding):
    asset_class = (holding['asset_class'] or '').strip()
    ticker = normalize_ticker_symbol(holding['ticker'])
    isin = normalize_isin(holding['isin'])

    ordered = []
    if asset_class == 'IF':
        ordered = [isin, ticker]
    else:
        ordered = [ticker, isin]

    seen = set()
    identifiers = []
    for candidate in ordered:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        identifiers.append(candidate)
    return identifiers


def fetch_stooq_price(identifier):
    normalized = normalize_market_identifier(identifier)
    if not normalized:
        raise ValueError('Ticker/identifier is required.')

    if is_isin(normalized):
        raise ValueError('Stooq lookup by ISIN is not supported.')

    candidates = [normalized]
    if '.' not in normalized:
        candidates.append(f'{normalized}.US')

    for symbol in candidates:
        try:
            url = STOOQ_QUOTE_URL.format(symbol=quote_plus(symbol.lower()))
            csv_text = fetch_text_with_headers(url)
            rows = list(csv.DictReader(io.StringIO(csv_text)))
            if not rows:
                continue
            close_value = (rows[0].get('Close') or '').strip()
            if not close_value or close_value == 'N/D':
                continue
            return {
                'price': float(close_value),
                'currency': None,
                'source': f'Stooq ({symbol})',
            }
        except Exception:
            continue

    raise ValueError('Stooq could not provide a valid close price.')


def resolve_yahoo_symbol(identifier):
    normalized = normalize_market_identifier(identifier)
    if not normalized:
        return None

    cached_symbol = get_cached_item(YAHOO_SYMBOL_CACHE, normalized, YAHOO_SYMBOL_CACHE_TTL_SECONDS)
    if cached_symbol:
        return cached_symbol

    persisted_symbol = get_persisted_symbol(normalized, YAHOO_SYMBOL_CACHE_TTL_SECONDS)
    if persisted_symbol:
        set_cached_item(YAHOO_SYMBOL_CACHE, normalized, persisted_symbol)
        return persisted_symbol

    errors = []
    for template in (YAHOO_SEARCH_URL, YAHOO_SEARCH_URL_ALT):
        url = template.format(query=quote_plus(normalized))
        try:
            payload = fetch_json_with_headers(url)
            for quote in (payload.get('quotes') or []):
                symbol = normalize_ticker_symbol(quote.get('symbol'))
                if symbol:
                    set_cached_item(YAHOO_SYMBOL_CACHE, normalized, symbol)
                    persist_symbol(normalized, symbol, source='yahoo')
                    return symbol
        except HTTPError as exc:
            errors.append(str(exc))
            continue
        except Exception as exc:
            errors.append(str(exc))
            continue

    if errors:
        raise ValueError('; '.join(errors))
    return None


def fetch_yahoo_price(identifier):
    normalized = normalize_market_identifier(identifier)
    if not normalized:
        raise ValueError('Ticker/identifier is required.')

    query_symbol = normalized
    if is_isin(normalized):
        resolved_symbol = resolve_yahoo_symbol(normalized)
        if not resolved_symbol:
            raise ValueError('Yahoo search could not resolve this ISIN.')
        query_symbol = resolved_symbol

    payload = None
    errors = []
    for template in (YAHOO_CHART_URL, YAHOO_CHART_URL_ALT):
        url = template.format(ticker=quote_plus(query_symbol))
        try:
            payload = fetch_json_with_headers(url)
            break
        except HTTPError as exc:
            errors.append(str(exc))
            continue
        except Exception as exc:
            errors.append(str(exc))
            continue

    if payload is None:
        raise ValueError('; '.join(errors) if errors else 'Yahoo chart request failed.')

    result_list = (((payload or {}).get('chart') or {}).get('result') or [])
    if not result_list:
        raise ValueError('Yahoo returned no chart result.')

    result = result_list[0]
    meta = result.get('meta') or {}
    quote_items = ((result.get('indicators') or {}).get('quote') or [])
    if not quote_items:
        raise ValueError('Yahoo returned no quote payload.')

    closes = quote_items[0].get('close') or []
    close_price = None
    for value in reversed(closes):
        if value is not None:
            close_price = float(value)
            break

    if close_price is None:
        raise ValueError('Yahoo returned no close values.')

    quote_currency = (meta.get('currency') or '').strip()
    # London listings quote in pence ('GBp'/'GBX'); normalizing that to GBP
    # would value the holding 100x too high.
    if quote_currency in ('GBp', 'GBX'):
        close_price /= 100.0
        quote_currency = 'GBP'

    return {
        'price': close_price,
        # None, not EUR, when Yahoo doesn't say: fetch_market_price falls back on it.
        'currency': normalize_currency(quote_currency) if quote_currency else None,
        'source': f'Yahoo ({query_symbol})',
    }


def fetch_market_price(identifier):
    errors = []
    normalized = normalize_market_identifier(identifier)
    cached_quote = get_cached_item(MARKET_QUOTE_CACHE, normalized, MARKET_QUOTE_CACHE_TTL_SECONDS)
    if cached_quote:
        return cached_quote

    identifier_is_isin = is_isin(normalized)
    stooq_quote = None
    if not identifier_is_isin:
        try:
            stooq_quote = fetch_stooq_price(identifier)
            if not stooq_quote.get('currency'):
                stooq_quote['currency'] = infer_quote_currency_from_ticker(identifier)
            if not stooq_quote.get('currency'):
                stooq_quote['currency'] = infer_quote_currency_from_stooq_source(stooq_quote.get('source'))
            if stooq_quote.get('currency'):
                set_cached_item(MARKET_QUOTE_CACHE, normalized, stooq_quote)
                return stooq_quote
        except Exception as exc:
            errors.append(str(exc))

    try:
        yahoo_quote = fetch_yahoo_price(identifier)
        if stooq_quote and stooq_quote.get('price'):
            # Keep Stooq as preferred price source, enrich with Yahoo currency.
            stooq_quote['currency'] = yahoo_quote.get('currency') or stooq_quote.get('currency')
            set_cached_item(MARKET_QUOTE_CACHE, normalized, stooq_quote)
            return stooq_quote
        set_cached_item(MARKET_QUOTE_CACHE, normalized, yahoo_quote)
        return yahoo_quote
    except Exception as exc:
        errors.append(str(exc))

    # Final fallback if Stooq had a price but currency enrichment failed.
    if stooq_quote and stooq_quote.get('price'):
        return stooq_quote

    if errors and all('429' in str(err) for err in errors):
        raise ValueError('Market data provider rate-limited the request (HTTP 429). Please retry in a minute.')

    raise ValueError('; '.join(errors) if errors else 'No provider returned a market price.')


def convert_quote_to_holding_currency(db, quote_price, quote_currency, holding_currency, base_currency):
    # A quote with no currency (Stooq when Yahoo is unavailable) is taken as is:
    # normalize_currency would call it EUR and "convert" a USD price.
    if not (quote_currency or '').strip():
        return float(quote_price)
    quote_currency = normalize_currency(quote_currency)
    holding_currency = normalize_currency(holding_currency)

    if quote_currency == holding_currency:
        return float(quote_price)

    if quote_currency not in SUPPORTED_CURRENCIES or holding_currency not in SUPPORTED_CURRENCIES:
        raise ValueError(f'Unsupported quote currency conversion {quote_currency} -> {holding_currency}.')

    ensure_daily_rates(db, base_currency)
    rate = get_conversion_rate(db, quote_currency, holding_currency)
    if rate is None:
        raise ValueError(f'No {quote_currency} -> {holding_currency} exchange rate; the price was not changed.')
    return float(quote_price) * rate


def detect_delimiter(sample_text):
    # Only the header line is trusted: descriptions in data rows may contain ';'.
    header = (sample_text or '').lstrip('﻿').split('\n', 1)[0]
    if '\t' in header:
        return '\t'
    if header.count(';') > header.count(','):
        return ';'
    return ','


def parse_amount_string(raw_amount):
    amount_str = (raw_amount or '').replace('"', '').replace(' ', '').strip()
    if not amount_str:
        raise ValueError('Missing amount')

    if ',' in amount_str and '.' in amount_str:
        # Both present: whichever comes last is the decimal separator.
        last_comma = amount_str.rfind(',')
        last_dot = amount_str.rfind('.')
        if last_comma > last_dot:
            amount_str = amount_str.replace('.', '').replace(',', '.')
        else:
            amount_str = amount_str.replace(',', '')
    else:
        separator = ',' if ',' in amount_str else '.' if '.' in amount_str else None
        if separator:
            integer_part, _, fraction = amount_str.rpartition(separator)
            digits = integer_part.lstrip('+-')
            is_grouping = amount_str.count(separator) > 1 or (
                len(fraction) == 3 and 1 <= len(digits) <= 3 and digits != '0'
            )
            # '1.234' / '1,234' / '1.234.567' are thousands; '12,5' / '0,5' / '0.125' are decimals.
            amount_str = amount_str.replace(separator, '') if is_grouping else amount_str.replace(separator, '.')

    value = float(amount_str)
    # 'inf', 'nan' or '1e999' in an import would make every balance and total infinite.
    if value != value or value in (float('inf'), float('-inf')):
        raise ValueError('Amount must be a finite number')
    return value


def parse_import_date(raw_date):
    normalized = (raw_date or '').strip()
    if not normalized:
        raise ValueError('Missing date')

    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%m/%d/%Y', '%d-%m-%Y', '%m-%d-%Y'):
        try:
            return datetime.strptime(normalized, fmt).strftime('%Y-%m-%d')
        except ValueError:
            continue
    raise ValueError(f"Invalid date format '{raw_date}'")


def normalized_key(*parts):
    return '||'.join((str(part or '').strip().lower() for part in parts))


def stable_transaction_id(account_name, account_currency, date, amount, description, payee):
    base = '|'.join([
        str(account_name or '').strip().lower(),
        str(account_currency or '').strip().upper(),
        str(date or '').strip(),
        f"{float(amount):.2f}",
        str(description or '').strip().lower(),
        str(payee or '').strip().lower(),
    ])
    digest = hashlib.sha256(base.encode('utf-8')).hexdigest()[:16]
    return f'auto_{digest}'


# Text a spreadsheet would run as a formula. Payees and descriptions come from
# third parties (anyone can send a transfer), and a formula such as
# =HYPERLINK/WEBSERVICE can send other cells to an outside server.
SPREADSHEET_FORMULA_PREFIXES = ('=', '+', '-', '@', '\t', '\r')


def spreadsheet_formula_like(value):
    # Leading apostrophes are looked through, so text that really starts with
    # one is escaped too and the round trip is exact ('=x -> ''=x -> '=x).
    return value.lstrip("'").startswith(SPREADSHEET_FORMULA_PREFIXES)


def spreadsheet_safe(value):
    """Prefix formula-like text with ' in CSV exports; numbers are left as they are."""
    if not isinstance(value, str) or not spreadsheet_formula_like(value):
        return value
    try:
        Decimal(value)
        return value
    except InvalidOperation:
        return "'" + value


def spreadsheet_unescape(value):
    """Undo spreadsheet_safe when this app's own export is imported again."""
    if value.startswith("'") and spreadsheet_formula_like(value[1:]):
        return value[1:]
    return value


def rows_to_csv_bytes(headers, rows):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(headers)
    for row in rows:
        writer.writerow([spreadsheet_safe(row.get(header, '')) for header in headers])
    return output.getvalue().encode('utf-8')


def csv_text_to_dict_rows(csv_text):
    # Excel's "CSV UTF-8" starts with a BOM, which str.strip() keeps on the first header.
    csv_text = (csv_text or '').lstrip('﻿')
    if not csv_text:
        return []
    delimiter = detect_delimiter(csv_text[:2000])
    reader = csv.DictReader(io.StringIO(csv_text), delimiter=delimiter)
    rows = []
    for row in reader:
        # A row longer than its header (the extra fields land under None) means an
        # unquoted delimiter shifted every later column, even when the field pushed
        # out is empty; importing it would book wrong values and create accounts named
        # after them. Spreadsheets that pad rows pad the header too ('' columns).
        if row.pop(None, None) is not None:
            raise ValueError(
                f'line {reader.line_num} has more fields than the header (an unquoted "{delimiter}"?)'
            )
        normalized = {
            str(k).strip().upper(): spreadsheet_unescape((v or '').strip()) for k, v in row.items()
        }
        if any(value for value in normalized.values()):
            rows.append(normalized)
    return rows


ACCOUNT_EXPORT_HEADERS = ['ACCOUNT_NAME', 'ACCOUNT_TYPE', 'CURRENCY', 'OPENING_BALANCE', 'CURRENT_BALANCE', 'CREATED_AT']


def fetch_accounts_export_rows(db, user_id):
    accounts = db.execute(
        '''SELECT id, name, account_type, currency, opening_balance, created_at
           FROM accounts WHERE user_id = ? ORDER BY name''',
        (user_id,),
    ).fetchall()
    rows = []
    for account in accounts:
        current_balance = get_account_current_balance(db, user_id, account['id'])
        rows.append({
            'ACCOUNT_NAME': account['name'],
            'ACCOUNT_TYPE': account['account_type'],
            'CURRENCY': normalize_currency(account['currency']),
            'OPENING_BALANCE': f"{float(account['opening_balance'] or 0):.2f}",
            'CURRENT_BALANCE': f"{float(current_balance):.2f}",
            'CREATED_AT': account['created_at'] or '',
        })
    return rows


CATEGORY_EXPORT_HEADERS = ['NAME', 'CATEGORY_TYPE', 'ICON', 'COLOR', 'EXPENSE_GROUP']


def fetch_categories_export_rows(db, user_id):
    categories = db.execute(
        '''SELECT name, category_type, icon, color, expense_group
           FROM categories WHERE user_id = ? ORDER BY category_type, name''',
        (user_id,),
    ).fetchall()
    return [{
        'NAME': row['name'],
        'CATEGORY_TYPE': row['category_type'],
        'ICON': row['icon'] or '',
        'COLOR': row['color'] or '',
        'EXPENSE_GROUP': row['expense_group'] or '',
    } for row in categories]


def fetch_rules_export_rows(db, user_id):
    rules = db.execute(
        '''SELECT r.pattern, r.match_field, r.is_regex, r.priority,
                  c.name AS category_name, c.category_type AS category_type
           FROM category_rules r
           JOIN categories c ON r.category_id = c.id
           WHERE r.user_id = ?
           ORDER BY r.priority DESC, r.pattern''',
        (user_id,),
    ).fetchall()
    return [{
        'PATTERN': row['pattern'],
        'CATEGORY_NAME': row['category_name'],
        'CATEGORY_TYPE': row['category_type'],
        'MATCH_FIELD': row['match_field'] or 'description',
        'IS_REGEX': '1' if row['is_regex'] else '0',
        'PRIORITY': str(row['priority'] if row['priority'] is not None else 0),
    } for row in rules]


def fetch_transactions_export_rows(db, user_id, filters=None):
    filters = filters or {}
    query = '''
        SELECT t.id_transaction, t.date, t.transaction_type, t.amount, t.description, t.payee,
               a.name AS account_name, a.currency AS account_currency, a.account_type,
               c.name AS category_name
        FROM transactions t
        JOIN accounts a ON t.account_id = a.id
        LEFT JOIN categories c ON t.category_id = c.id
        WHERE t.user_id = ?
    '''
    params = [user_id]

    account_id = filters.get('account_id')
    category_id = filters.get('category_id')
    uncategorized = category_id == 'none'
    trans_type = filters.get('type')
    start_date = filters.get('start_date')
    end_date = filters.get('end_date')
    search = (filters.get('search') or '').strip()

    if account_id:
        query += ' AND t.account_id = ?'
        params.append(account_id)
    if uncategorized:
        query += ' AND t.category_id IS NULL'
    elif category_id:
        query += ' AND t.category_id = ?'
        params.append(category_id)
    if trans_type:
        query += ' AND t.transaction_type = ?'
        params.append(trans_type)
    if start_date:
        query += ' AND t.date >= ?'
        params.append(start_date)
    if end_date:
        query += ' AND t.date <= ?'
        params.append(end_date)
    if search:
        query += ' AND (t.description LIKE ? OR t.payee LIKE ?)'
        params.extend([f'%{search}%', f'%{search}%'])

    query += ' ORDER BY t.date DESC, t.id DESC'

    records = db.execute(query, params).fetchall()
    rows = []
    for row in records:
        amount_value = signed_transaction_amount(row)

        rows.append({
            'ID_TRANSACTION': row['id_transaction'] or '',
            'DATE': row['date'],
            'AMOUNT': f"{amount_value:.2f}",
            'CATEGORY': row['category_name'] or '',
            'DESCRIPTION': row['description'] or '',
            'PAYEE': row['payee'] or '',
            'ACCOUNT_NAME': row['account_name'],
            'ACCOUNT_CURRENCY': normalize_currency(row['account_currency']),
            'ACCOUNT_TYPE': row['account_type'],
            'TRANSACTION_TYPE': row['transaction_type'],
        })
    return rows


TRANSACTION_EXPORT_HEADERS = [
    'ID_TRANSACTION', 'DATE', 'AMOUNT', 'CATEGORY', 'DESCRIPTION', 'PAYEE',
    'ACCOUNT_NAME', 'ACCOUNT_CURRENCY', 'ACCOUNT_TYPE', 'TRANSACTION_TYPE',
]


def upsert_accounts_from_rows(db, user_id, account_rows):
    existing = db.execute(
        '''SELECT id, name, account_type, currency
           FROM accounts WHERE user_id = ?''',
        (user_id,),
    ).fetchall()
    cache = {
        normalized_key(row['name'], row['currency'], row['account_type']): row['id']
        for row in existing
    }
    created = 0

    for row in account_rows:
        name = (row.get('ACCOUNT_NAME') or '').strip()
        if not name:
            continue
        account_type = (row.get('ACCOUNT_TYPE') or 'checking').strip().lower()
        currency = normalize_currency(row.get('CURRENCY'))
        key = normalized_key(name, currency, account_type)

        if key not in cache:
            db.execute(
                '''INSERT INTO accounts (user_id, name, account_type, currency, balance)
                   VALUES (?, ?, ?, ?, 0)''',
                (user_id, name, account_type, currency),
            )
            cache[key] = db.execute('SELECT last_insert_rowid()').fetchone()[0]
            created += 1
        # Older backups have no OPENING_BALANCE column: leave the account's as it is.
        try:
            opening_balance = parse_amount_string(row.get('OPENING_BALANCE'))
        except ValueError:
            continue
        db.execute(
            'UPDATE accounts SET opening_balance = ? WHERE id = ? AND user_id = ?',
            (opening_balance, cache[key], user_id),
        )

    return cache, created


def upsert_categories_from_rows(db, user_id, category_rows):
    existing = db.execute(
        'SELECT id, name, category_type FROM categories WHERE user_id = ?',
        (user_id,),
    ).fetchall()
    cache = {normalized_key(row['name'], row['category_type']): row['id'] for row in existing}
    inserted = 0
    updated = 0

    for row in category_rows:
        name = (row.get('NAME') or '').strip()
        category_type = (row.get('CATEGORY_TYPE') or '').strip().lower()
        if not name or category_type not in ('income', 'expense', 'transfer'):
            continue

        icon = (row.get('ICON') or '📁').strip() or '📁'
        color = normalize_category_color(row.get('COLOR'))
        expense_group = normalize_expense_group(category_type, row.get('EXPENSE_GROUP'))
        key = normalized_key(name, category_type)
        existing_id = cache.get(key)

        if existing_id:
            # A file from before expense groups has no such column: keep the group set here.
            db.execute(
                '''UPDATE categories
                   SET icon = ?, color = ?, expense_group = CASE WHEN ? THEN ? ELSE expense_group END
                   WHERE id = ? AND user_id = ?''',
                (icon, color, 'EXPENSE_GROUP' in row, expense_group, existing_id, user_id),
            )
            updated += 1
        else:
            db.execute(
                '''INSERT INTO categories (user_id, name, category_type, icon, color, expense_group)
                   VALUES (?, ?, ?, ?, ?, ?)''',
                (user_id, name, category_type, icon, color, expense_group),
            )
            new_id = db.execute('SELECT last_insert_rowid()').fetchone()[0]
            cache[key] = new_id
            inserted += 1

    return cache, inserted, updated


def upsert_rules_from_rows(db, user_id, rule_rows, category_cache):
    inserted = 0
    updated = 0
    skipped = 0
    errors = []

    for idx, row in enumerate(rule_rows, 1):
        pattern = (row.get('PATTERN') or '').strip()
        category_name = (row.get('CATEGORY_NAME') or '').strip()
        category_type = (row.get('CATEGORY_TYPE') or 'expense').strip().lower()
        match_field = (row.get('MATCH_FIELD') or 'description').strip().lower()
        is_regex = 1 if str(row.get('IS_REGEX', '0')).strip() in ('1', 'true', 'True') else 0
        priority_raw = (row.get('PRIORITY') or '0').strip()

        if not pattern or not category_name:
            skipped += 1
            continue

        try:
            priority = int(priority_raw)
        except ValueError:
            priority = 0

        category_id = category_cache.get(normalized_key(category_name, category_type))
        if not category_id:
            skipped += 1
            errors.append(f"Rule row {idx}: category '{category_name}' ({category_type}) not found")
            continue

        existing = db.execute(
            '''SELECT id FROM category_rules
               WHERE user_id = ? AND category_id = ? AND pattern = ? AND match_field = ? AND is_regex = ?''',
            (user_id, category_id, pattern, match_field, is_regex),
        ).fetchone()

        if existing:
            db.execute(
                '''UPDATE category_rules SET priority = ? WHERE id = ? AND user_id = ?''',
                (priority, existing['id'], user_id),
            )
            updated += 1
        else:
            db.execute(
                '''INSERT INTO category_rules (user_id, category_id, pattern, match_field, is_regex, priority)
                   VALUES (?, ?, ?, ?, ?, ?)''',
                (user_id, category_id, pattern, match_field, is_regex, priority),
            )
            inserted += 1

    return inserted, updated, skipped, errors


def resolve_or_create_account_id(db, user_id, account_cache, account_name, account_currency, account_type=None):
    normalized_name = (account_name or '').strip()
    if not normalized_name:
        return None

    normalized_currency = normalize_currency(account_currency)
    if not (account_type or '').strip():
        # Older backups carry no ACCOUNT_TYPE per transaction: reuse the account
        # with this name and currency when that is unambiguous.
        prefix = normalized_key(normalized_name, normalized_currency) + '||'
        matches = {cid for key, cid in account_cache.items() if key.startswith(prefix)}
        if len(matches) == 1:
            return matches.pop()

    normalized_type = (account_type or 'checking').strip().lower()
    key = normalized_key(normalized_name, normalized_currency, normalized_type)
    existing_id = account_cache.get(key)
    if existing_id:
        return existing_id

    db.execute(
        '''INSERT INTO accounts (user_id, name, account_type, currency, balance)
           VALUES (?, ?, ?, ?, 0)''',
        (user_id, normalized_name, normalized_type, normalized_currency),
    )
    new_id = db.execute('SELECT last_insert_rowid()').fetchone()[0]
    account_cache[key] = new_id
    return new_id


def resolve_category_id(category_cache, category_name, category_type):
    if not category_name:
        return None

    normalized_name = category_name.strip()
    if not normalized_name:
        return None

    normalized_type = (category_type or '').strip().lower()
    if normalized_type:
        direct = category_cache.get(normalized_key(normalized_name, normalized_type))
        if direct:
            return direct

    for key, cat_id in category_cache.items():
        name_part = key.split('||')[0]
        if name_part == normalized_name.lower():
            return cat_id
    return None


def upsert_transactions_from_rows(db, user_id, transaction_rows, account_cache, category_cache):
    imported = 0
    updated = 0
    skipped = 0
    errors = []

    for idx, row in enumerate(transaction_rows, 1):
        try:
            account_name = (row.get('ACCOUNT_NAME') or '').strip()
            account_currency = row.get('ACCOUNT_CURRENCY') or DEFAULT_BASE_CURRENCY
            account_type = row.get('ACCOUNT_TYPE') or None
            account_id = resolve_or_create_account_id(
                db, user_id, account_cache, account_name, account_currency, account_type
            )
            if not account_id:
                skipped += 1
                errors.append(f'Row {idx}: account is required')
                continue

            date_value = parse_import_date(row.get('DATE'))
            amount_value = parse_amount_string(row.get('AMOUNT'))

            transaction_type = (row.get('TRANSACTION_TYPE') or '').strip().lower()
            if transaction_type not in ('income', 'expense', 'transfer'):
                transaction_type = 'income' if amount_value >= 0 else 'expense'

            description = (row.get('DESCRIPTION') or '').strip()
            payee = (row.get('PAYEE') or '').strip()
            category_name = (row.get('CATEGORY') or '').strip()
            category_type = (row.get('CATEGORY_TYPE') or '').strip().lower()
            category_id = resolve_category_id(category_cache, category_name, category_type)

            id_transaction = (row.get('ID_TRANSACTION') or '').strip()
            if not id_transaction:
                id_transaction = stable_transaction_id(
                    account_name, account_currency, date_value, abs(amount_value), description, payee
                )

            outcome = upsert_transaction_by_external_id(
                db, user_id,
                {
                    'account_id': account_id,
                    'category_id': category_id,
                    'transaction_type': transaction_type,
                    'amount': amount_value,
                    'description': description,
                    'payee': payee,
                    'date': date_value,
                    'id_transaction': id_transaction,
                },
                [id_transaction],
                account_scope=account_id,
            )
            if outcome == 'inserted':
                imported += 1
            else:
                updated += 1
        except Exception as exc:
            skipped += 1
            errors.append(f'Row {idx}: {exc}')

    return imported, updated, skipped, errors


def slugify_filename(value):
    clean = re.sub(r'[^a-zA-Z0-9]+', '_', str(value or '').strip()).strip('_').lower()
    return clean or 'account'


def read_xlsx_sheet_rows(file_storage, sheet_name):
    try:
        openpyxl = importlib.import_module('openpyxl')
    except ImportError as exc:
        raise RuntimeError('openpyxl is required for XLSX import/export') from exc

    workbook = openpyxl.load_workbook(filename=io.BytesIO(file_storage.read()), data_only=True)
    if sheet_name not in workbook.sheetnames:
        return []

    sheet = workbook[sheet_name]
    values = list(sheet.values)
    if not values:
        return []

    headers = [str(col or '').strip().upper() for col in values[0]]
    rows = []
    for raw_row in values[1:]:
        row = {}
        has_content = False
        for idx, header in enumerate(headers):
            if not header:
                continue
            cell = raw_row[idx] if idx < len(raw_row) else None
            text_value = '' if cell is None else str(cell).strip()
            if text_value:
                has_content = True
            row[header] = text_value
        if has_content:
            rows.append(row)
    return rows


@app.route('/options')
@login_required
def options():
    db = get_db()
    base_currency = get_user_base_currency(current_user.id)
    ensure_daily_rates(db, base_currency)

    rate_rows = db.execute(
        '''SELECT from_currency, to_currency, rate, provider, updated_at
           FROM exchange_rates
           WHERE to_currency = ?
           ORDER BY CASE WHEN from_currency = ? THEN 0 ELSE 1 END, from_currency ASC''',
        (base_currency, base_currency),
    ).fetchall()

    if not any(row['from_currency'] == base_currency for row in rate_rows):
        synthetic_row = {
            'from_currency': base_currency,
            'to_currency': base_currency,
            'rate': 1.0,
            'provider': 'system',
            'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }
        rate_rows = [synthetic_row] + list(rate_rows)

    return render_template(
        'options.html',
        base_currency=base_currency,
        rates=rate_rows,
        currencies=sorted(SUPPORTED_CURRENCIES),
        password_min_length=PASSWORD_MIN_LENGTH,
    )


@app.route('/options/base-currency', methods=['POST'])
@login_required
def set_base_currency():
    db = get_db()
    next_currency = normalize_currency(request.form.get('base_currency', DEFAULT_BASE_CURRENCY))

    if next_currency not in SUPPORTED_CURRENCIES:
        flash('Unsupported base currency.', 'danger')
        return redirect(url_for('options'))

    db.execute(
        'UPDATE users SET base_currency = ? WHERE id = ?',
        (next_currency, current_user.id),
    )
    db.commit()
    flash(f'Base currency updated to {next_currency}.', 'success')
    return redirect(url_for('options'))


@app.route('/options/sync-rates', methods=['POST'])
@login_required
def sync_exchange_rates():
    db = get_db()
    base_currency = get_user_base_currency(current_user.id)

    try:
        upserted = sync_rates_for_base(db, base_currency)
        db.commit()
        kept = db.execute(
            "SELECT COUNT(*) FROM exchange_rates WHERE to_currency = ? AND provider = 'manual'", (base_currency,)
        ).fetchone()[0]
        flash(
            f'Synced {upserted} ECB exchange rates for {base_currency}.'
            + (f' Kept {kept} manual rate(s); use "Use ECB" on a row to drop one.' if kept else ''),
            'success',
        )
    except Exception as exc:
        flash(f'Failed to sync ECB rates: {exc}', 'danger')

    return redirect(url_for('options'))


@app.route('/options/rates/reset', methods=['POST'])
@login_required
def reset_exchange_rate():
    """Drop a manual rate so the pair goes back to the ECB rate (direct or crossed
    through the base currency)."""
    db = get_db()
    from_currency = normalize_currency(request.form.get('from_currency', ''))
    to_currency = normalize_currency(request.form.get('to_currency', ''))
    base_currency = get_user_base_currency(current_user.id)
    # Fetch first: dropping the manual rate while the ECB is unreachable would leave
    # the pair with no rate at all until the next day's sync.
    try:
        rates = fetch_ecb_rates_for_base(base_currency)
    except Exception:
        flash(f'The ECB is unreachable now; {from_currency} -> {to_currency} keeps its manual rate.', 'warning')
        return redirect(url_for('options'))
    db.execute(
        "DELETE FROM exchange_rates WHERE from_currency = ? AND to_currency = ? AND provider = 'manual'",
        (from_currency, to_currency),
    )
    sync_rates_for_base(db, base_currency, rates)
    db.commit()
    flash(f'{from_currency} -> {to_currency} now follows the ECB rate.', 'success')
    return redirect(url_for('options'))


@app.route('/options/rates/update', methods=['POST'])
@login_required
def update_exchange_rate():
    db = get_db()
    from_currency = normalize_currency(request.form.get('from_currency', ''))
    to_currency = normalize_currency(request.form.get('to_currency', ''))

    if from_currency not in SUPPORTED_CURRENCIES or to_currency not in SUPPORTED_CURRENCIES:
        flash('Unsupported currency code.', 'danger')
        return redirect(url_for('options'))

    try:
        # form_amount refuses 'nan' (which passed `<= 0` and broke the NOT NULL column)
        # and 'inf' (which made every converted total infinite).
        rate = form_amount('rate', 'Rate')
        if rate <= 0:
            raise FormInputError('Rate must be a valid positive number.')
    except FormInputError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('options'))

    # The form is pre-filled with the stored rate at 6 decimals: saving it unchanged
    # must not pin an ECB rate as a manual one (which the daily sync then keeps).
    existing = db.execute(
        'SELECT rate FROM exchange_rates WHERE from_currency = ? AND to_currency = ?', (from_currency, to_currency)
    ).fetchone()
    if existing and round(existing['rate'], 6) == round(rate, 6):
        flash(f'Rate {from_currency} -> {to_currency} unchanged.', 'info')
        return redirect(url_for('options'))

    db.execute(
        '''INSERT INTO exchange_rates (from_currency, to_currency, rate, provider, updated_at)
           VALUES (?, ?, ?, 'manual', CURRENT_TIMESTAMP)
           ON CONFLICT(from_currency, to_currency)
           DO UPDATE SET rate = excluded.rate, provider = excluded.provider, updated_at = CURRENT_TIMESTAMP''',
        (from_currency, to_currency, rate),
    )
    db.commit()
    flash(f'Updated rate {from_currency} -> {to_currency}.', 'success')
    return redirect(url_for('options'))


def create_default_categories(user_id):
    db = get_db()
    default_categories = [
        ('Income', 'income', '💰', '#28a745', None),
        ('Salary', 'income', '💵', '#28a745', None),
        ('Groceries', 'expense', '🛒', '#dc3545', 'optimizable'),
        ('Utilities', 'expense', '💡', '#fd7e14', 'optimizable'),
        ('Transportation', 'expense', '🚗', '#17a2b8', 'optimizable'),
        ('Entertainment', 'expense', '🎬', '#6f42c1', 'discretionary'),
        ('Dining Out', 'expense', '🍽️', '#e83e8c', 'discretionary'),
        ('Shopping', 'expense', '🛍️', '#20c997', 'discretionary'),
        ('Healthcare', 'expense', '🏥', '#007bff', 'optimizable'),
        ('Housing', 'expense', '🏠', '#6c757d', 'fixed'),
        ('Transfer', 'transfer', '↔️', '#adb5bd', None),
    ]
    for name, cat_type, icon, color, expense_group in default_categories:
        db.execute(
            '''INSERT INTO categories (user_id, name, category_type, icon, color, expense_group)
               VALUES (?, ?, ?, ?, ?, ?)''',
            (user_id, name, cat_type, icon, color, expense_group)
        )
    db.commit()


def load_category_rules(db, user_id):
    return db.execute('''
        SELECT r.*, c.name as category_name
        FROM category_rules r
        JOIN categories c ON r.category_id = c.id
        WHERE r.user_id = ?
        ORDER BY r.priority DESC, r.id ASC
    ''', (user_id,)).fetchall()


def rule_amount_matches(rule, amount):
    """A rule's optional amount range (min inclusive, max exclusive, on the absolute
    amount). Without a known amount, only rules without a range match."""
    low, high = rule['min_amount'], rule['max_amount']
    if low is None and high is None:
        return True
    if amount is None:
        return False
    size = abs(float(amount))
    return (low is None or size >= low) and (high is None or size < high)


def auto_categorize_transaction(user_id, description, payee, rules=None, amount=None):
    """Try to match a transaction to a category based on rules. Pass `rules`
    (from load_category_rules) when categorizing many rows at once."""
    if rules is None:
        rules = load_category_rules(get_db(), user_id)
    if amount is not None and not float(amount):
        return None  # zero-amount rows (card authorisations, voids) are not worth categorising

    for rule in rules:
        if not rule_amount_matches(rule, amount):
            continue
        # match_field 'payee' = payee only; anything else = description and payee.
        if rule['match_field'] == 'payee':
            text_to_match = payee or ''
        else:
            text_to_match = f"{description or ''} {payee or ''}"
        if rule['is_regex']:
            try:
                # Never lowercase a regex: that turns \D \S \W into \d \s \w.
                if re.search(rule['pattern'], text_to_match, re.IGNORECASE):
                    return rule['category_id']
            except re.error:
                continue
        elif rule['pattern'].lower() in text_to_match.lower():
            return rule['category_id']

    return None


# The bank's own category labels (Revolut's) -> the category of the same name here.
BANK_CATEGORY_NAMES = {
    'groceries': 'Alimentación',
    'restaurants': 'Restaurantes',
    'shopping': 'Compras',
    'entertainment': 'Entretenimiento',
    'travel': 'Viajes',
    'health': 'Salud',
    'utilities': 'Facturas',
    'transport': 'Transporte',
}


def match_import_category(user_id, rules, categories, description, payee, category_text, amount=None):
    """(category id, matched by a user rule) for an imported row: a user rule first,
    else a loose name match against the category text the bank export provides."""
    category_id = auto_categorize_transaction(
        user_id, description, payee or category_text, rules=rules, amount=amount
    )
    if category_id:
        return category_id, True
    if amount is not None and not float(amount):
        return None, False
    if category_text:
        text = category_text.lower()
        mapped = BANK_CATEGORY_NAMES.get(text)
        for cat in categories:
            if mapped and cat['name'].lower() == mapped.lower():
                return cat['id'], False
        for cat in categories:
            if cat['name'].lower() in text or text in cat['name'].lower():
                return cat['id'], False
    return None, False


def upsert_transaction_by_external_id(db, user_id, values, match_ids, account_scope=None):
    """Insert a transaction, or refresh the existing one carrying the same external id.

    `values` holds account_id, category_id, transaction_type, amount, description,
    payee, date and id_transaction; amount is the signed bank amount (- = money out).
    It is stored signed for transfers and as a magnitude for income/expense.
    `match_ids` are tried in order (e.g. the id and a legacy id); `account_scope`
    limits the lookup to one account (None = user-wide). An entry may also be an
    (id, account_id) pair, looked up in that account only.
    On update the bank data (account, amount, date, text) is refreshed, but a
    category or transaction type already on the row is kept, so re-importing never
    undoes manual categorization or a row you marked as a transfer.
    Returns 'inserted', 'updated' or 'migrated' (matched through a fallback id)."""
    signed_amount = float(values['amount'])
    existing = []
    matched_index = 0
    for matched_index, match in enumerate(i for i in match_ids if i):
        external_id, scope_account = match if isinstance(match, tuple) else (match, account_scope)
        params = [user_id, external_id]
        scope = ''
        if scope_account is not None:
            scope = ' AND account_id = ?'
            params.append(scope_account)
        existing = db.execute(
            f'SELECT id FROM transactions WHERE user_id = ? AND id_transaction = ?{scope} ORDER BY id DESC',
            params,
        ).fetchall()
        if existing:
            break

    if not existing:
        db.execute(
            '''INSERT INTO transactions
               (user_id, account_id, category_id, transaction_type, amount, description, payee, date, id_transaction)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (user_id, values['account_id'], values['category_id'], values['transaction_type'],
             signed_amount if values['transaction_type'] == 'transfer' else abs(signed_amount),
             values['description'], values['payee'], values['date'], values['id_transaction']),
        )
        return 'inserted'

    keep_id = existing[0]['id']
    # The kept transaction type decides how the amount is stored.
    db.execute(
        '''UPDATE transactions
           SET account_id = ?, category_id = COALESCE(category_id, ?),
               amount = CASE WHEN transaction_type = 'transfer' THEN ? ELSE ? END,
               description = ?, payee = ?, date = ?, id_transaction = ?
           WHERE id = ? AND user_id = ?''',
        (values['account_id'], values['category_id'], signed_amount, abs(signed_amount),
         values['description'], values['payee'], values['date'], values['id_transaction'], keep_id, user_id),
    )
    # Clean up any older duplicates for the same id.
    for duplicate_row in existing[1:]:
        db.execute('DELETE FROM transactions WHERE id = ? AND user_id = ?', (duplicate_row['id'], user_id))
    return 'migrated' if matched_index > 0 else 'updated'


def is_transfer_like_category(category_text):
    """Return True when CSV category text clearly indicates a transfer."""
    if not category_text:
        return False

    normalized = category_text.strip().lower()
    transfer_tokens = [
        'transfer',
        'transferencia',
        'transferencia interna',
        'traspaso',
        'ahorros',
        'savings',
        'internal transfer',
    ]
    return any(token in normalized for token in transfer_tokens)


def signed_transaction_amount(transaction):
    """Effect of a transaction on its account's balance: income +, expense -, and
    transfers carry their own sign (+ into the account, - out of it)."""
    amount = float(transaction['amount'] or 0)
    return -amount if transaction['transaction_type'] == 'expense' else amount


app.jinja_env.globals['signed_amount'] = signed_transaction_amount


def get_accounts_with_balances(db, user_id):
    """Accounts with calculated_balance = opening balance + income - expense
    + (signed) transfers of their transactions."""
    return db.execute('''
        SELECT a.*,
            COALESCE(a.opening_balance, 0)
            + COALESCE(SUM(CASE WHEN t.transaction_type = 'expense' THEN -t.amount
                                ELSE t.amount END), 0) as calculated_balance
        FROM accounts a
        LEFT JOIN transactions t ON t.account_id = a.id AND t.user_id = a.user_id
        WHERE a.user_id = ?
        GROUP BY a.id
        ORDER BY a.name
    ''', (user_id,)).fetchall()


def shift_month(month, offset):
    """'YYYY-MM' moved `offset` months (negative goes back)."""
    index = int(month[:4]) * 12 + int(month[5:7]) - 1 + offset
    return f'{index // 12:04d}-{index % 12 + 1:02d}'


def month_span(start_month, end_month):
    """Every 'YYYY-MM' from start_month to end_month, both included."""
    months = []
    while start_month <= end_month:
        months.append(start_month)
        start_month = shift_month(start_month, 1)
    return months


def month_date_range(months):
    """(first day, first day after) of consecutive months, for `t.date >= ? AND t.date < ?`."""
    return months[0] + '-01', shift_month(months[-1], 1) + '-01'


# Income and spending leave out transfers: the 'transfer' rows, and also income or
# expense rows filed under a transfer category (an explicit type in an imported file,
# or a row edited by hand), which are money moving between pockets, not spent or earned.
CASH_FLOW_ROW_SQL = '''t.transaction_type IN ('income', 'expense')
    AND NOT EXISTS (SELECT 1 FROM categories tc
                    WHERE tc.id = t.category_id AND tc.category_type = 'transfer')'''

# A row counts on its category's side (needs `categories c` joined on the row's category):
# a refund booked as income under an expense category lowers that category's spending
# instead of counting as income, and an expense under an income category lowers that
# income. Rows without a category go by their own type.
CASH_FLOW_SIDE_SQL = 'COALESCE(c.category_type, t.transaction_type)'
CASH_FLOW_NET_AMOUNT_SQL = f'CASE WHEN t.transaction_type = {CASH_FLOW_SIDE_SQL} THEN t.amount ELSE -t.amount END'


def first_cash_flow_month(db, user_id):
    """Month of the first income or expense, or None."""
    row = db.execute(f'''
        SELECT MIN(t.date) AS first_date FROM transactions t
        WHERE t.user_id = ? AND {CASH_FLOW_ROW_SQL}
    ''', (user_id,)).fetchone()
    return row['first_date'][:7] if row and row['first_date'] else None


def monthly_cash_flow(db, user_id, base_currency, months):
    """[{month, income, expenses, savings}] in base currency for consecutive months
    (oldest first), empty months as zeros. Transfers are neither income nor spending, and
    refunds net against their category (CASH_FLOW_SIDE_SQL), which leaves savings as is."""
    totals = {month: {'month': month, 'income': 0.0, 'expenses': 0.0} for month in months}
    if months:
        rows = db.execute(f'''
            SELECT strftime('%Y-%m', t.date) AS month, {CASH_FLOW_SIDE_SQL} AS side,
                   {CASH_FLOW_NET_AMOUNT_SQL} AS amount, a.currency AS account_currency
            FROM transactions t
            LEFT JOIN categories c ON t.category_id = c.id AND c.user_id = t.user_id
            JOIN accounts a ON t.account_id = a.id
            WHERE t.user_id = ? AND {CASH_FLOW_ROW_SQL} AND t.date >= ? AND t.date < ?
        ''', (user_id, *month_date_range(months))).fetchall()
        for row in rows:
            entry = totals[row['month']]
            converted = convert_amount(db, row['amount'], row['account_currency'], base_currency)
            entry['income' if row['side'] == 'income' else 'expenses'] += converted
    for entry in totals.values():
        entry['savings'] = entry['income'] - entry['expenses']
    return list(totals.values())


def cash_flow_summary(months):
    """Totals, monthly averages and savings rate of monthly_cash_flow rows."""
    income = sum(month['income'] for month in months)
    expenses = sum(month['expenses'] for month in months)
    count = len(months) or 1
    return {
        'months': len(months),
        'income': income,
        'expenses': expenses,
        'savings': income - expenses,
        'avg_income': income / count,
        'avg_expenses': expenses / count,
        'avg_savings': (income - expenses) / count,
        'savings_rate': (income - expenses) / income * 100 if income > 0 else None,
    }


def complete_months(start_month, end_month, current_month, first_month):
    """The months between start and end (both included) that are over and have data
    around them: not before first_month, not the current month or later. When none is
    over yet, the current month alone, so a brand-new period still shows something."""
    start_month = max(start_month, first_month)
    months = month_span(start_month, min(end_month, shift_month(current_month, -1)))
    if not months and start_month <= current_month <= end_month:
        months = [current_month]
    return months


# Cash-flow periods counted back from today: key -> (complete months, label).
RECENT_CASH_FLOW_PERIODS = {'12m': (12, 'Last 12 months'), '3m': (3, 'Last 3 months')}


def cash_flow_period(db, user_id, period, current_month):
    """Months a cash-flow view covers: `period` is a RECENT_CASH_FLOW_PERIODS key
    ('12m', '3m': the last N complete months) or a year 'YYYY'. Averages only use
    complete months; the chart adds the month in progress.
    Returns {key, label, months, chart_months, years}."""
    # min(): a future-dated row mustn't start the period after today.
    first_month = min(first_cash_flow_month(db, user_id) or current_month, current_month)
    years = [str(year) for year in range(int(current_month[:4]), int(first_month[:4]) - 1, -1)]
    if period in years:
        months = complete_months(f'{period}-01', f'{period}-12', current_month, first_month)
        chart_months = month_span(months[0], min(f'{period}-12', current_month)) if months else []
        label = period
    else:
        if period not in RECENT_CASH_FLOW_PERIODS:
            period = '12m'
        count, label = RECENT_CASH_FLOW_PERIODS[period]
        months = complete_months(shift_month(current_month, -count), current_month, current_month, first_month)
        chart_months = month_span(months[0], current_month)
    return {'key': period, 'label': label, 'months': months, 'chart_months': chart_months, 'years': years}


def yearly_cash_flow(db, user_id, base_currency, current_month):
    """One cash_flow_summary per calendar year with data, newest first, over each year's
    complete months (a year that isn't over, or started mid-year, averages fewer)."""
    first_month = first_cash_flow_month(db, user_id)
    if not first_month:
        return []
    first_month = min(first_month, current_month)
    by_month = {row['month']: row for row in
                monthly_cash_flow(db, user_id, base_currency, month_span(first_month, current_month))}
    years = []
    for year in range(int(current_month[:4]), int(first_month[:4]) - 1, -1):
        months = complete_months(f'{year}-01', f'{year}-12', current_month, first_month)
        summary = cash_flow_summary([by_month[month] for month in months])
        summary['year'] = str(year)
        summary['partial'] = len(months) < 12
        years.append(summary)
    return years


def category_totals(db, user_id, base_currency, months, transaction_type='expense'):
    """Income or expense per category over consecutive months, largest first:
    {name, icon, color, expense_group, total, monthly_avg, share_pct}. Rows without a
    category are one 'Uncategorized' entry, so the totals add up to the period's.
    Totals are net of refunds, so a category refunded more than it spent is negative,
    and one refunded in full is left out."""
    if not months:
        return []
    rows = db.execute(f'''
        SELECT c.id, c.name, c.icon, c.color, c.expense_group,
               {CASH_FLOW_NET_AMOUNT_SQL} AS amount, a.currency AS account_currency
        FROM transactions t
        LEFT JOIN categories c ON t.category_id = c.id AND c.user_id = t.user_id
        JOIN accounts a ON t.account_id = a.id
        WHERE t.user_id = ? AND {CASH_FLOW_ROW_SQL} AND {CASH_FLOW_SIDE_SQL} = ? AND t.date >= ? AND t.date < ?
    ''', (user_id, transaction_type, *month_date_range(months))).fetchall()

    totals = {}
    for row in rows:
        entry = totals.setdefault(row['id'], {
            'name': row['name'] or 'Uncategorized', 'icon': row['icon'] or '❔',
            'color': row['color'] or '#adb5bd', 'expense_group': row['expense_group'], 'total': 0.0,
        })
        entry['total'] += convert_amount(db, row['amount'], row['account_currency'], base_currency)
    totals = {key: entry for key, entry in totals.items() if abs(entry['total']) >= 0.005}
    grand_total = sum(entry['total'] for entry in totals.values())
    for entry in totals.values():
        entry['monthly_avg'] = entry['total'] / len(months)
        entry['share_pct'] = entry['total'] / grand_total * 100 if grand_total > 0 else 0.0
    return sorted(totals.values(), key=lambda item: item['total'], reverse=True)


def income_split(summary, expense_categories):
    """Where a period's income went: the spending of each EXPENSE_GROUPS group (from
    the period's expense category_totals, so net of refunds), spending in no group
    (only when there is some), then what was saved. Each part: {key, label, color,
    hint, total, monthly_avg, income_pct (None without income), bar_pct, categories}.
    bar_pct sizes the parts on one bar as long as the larger of income and spending:
    spending more than you earn fills it with no room left for savings."""
    months = summary['months'] or 1
    groups = {key: {'key': key, **group, 'total': 0.0, 'categories': []} for key, group in EXPENSE_GROUPS.items()}
    unclassified = {'key': 'unclassified', **UNCLASSIFIED_SPENDING, 'total': 0.0, 'categories': []}
    for category in expense_categories:
        part = groups.get(category['expense_group'], unclassified)
        part['total'] += category['total']
        part['categories'].append(category)
    saved = {'key': 'saved', 'label': 'Saved', 'color': SAVED_COLOR, 'hint': 'Income left after spending',
             'total': summary['savings'], 'categories': []}
    parts = list(groups.values()) + ([unclassified] if unclassified['categories'] else []) + [saved]
    income = summary['income']
    bar_length = max(income, summary['expenses'])
    for part in parts:
        part['monthly_avg'] = part['total'] / months
        part['income_pct'] = part['total'] / income * 100 if income > 0 else None
        part['bar_pct'] = max(part['total'], 0) / bar_length * 100 if bar_length > 0 else 0.0
    return parts


def liquidity_in_months(liquidity, summary, split):
    """`liquidity` in months of a period's averages: {usual, essential, income}.
    usual and essential: how long it lasts at the income_split's monthly spending,
    without the extraordinary, and of the ESSENTIAL_EXPENSE_GROUPS alone; income: how
    many months of the cash_flow_summary's income it is. None where that average
    isn't positive."""
    spending = {part['key']: part['monthly_avg'] for part in split if part['key'] != 'saved'}
    usual = sum(avg for key, avg in spending.items() if key != 'extraordinary')
    essential = sum(spending[key] for key in ESSENTIAL_EXPENSE_GROUPS)
    income = summary['avg_income']
    return {
        'usual': liquidity / usual if usual > 0 else None,
        'essential': liquidity / essential if essential > 0 else None,
        'income': liquidity / income if income > 0 else None,
    }


def savings_destinations(db, user_id, base_currency, months, savings):
    """Where a period's savings went: the money put into the holdings of the
    Investments page (buys and deposits, less sales and withdrawals) per asset
    class, and the rest, which stayed in the accounts as cash (negative when more
    was invested than saved). Largest first: {name, hint, total, monthly_avg,
    savings_pct (None unless something was saved), liquid, holdings}."""
    if not months:
        return []
    classes = {}
    for row in db.execute('''
        SELECT h.asset_class, h.asset_name, o.operation_type, o.amount, o.currency
        FROM investment_operations o
        JOIN investment_holdings h ON h.id = o.holding_id AND h.user_id = o.user_id
        JOIN accounts a ON a.id = h.account_id AND a.user_id = h.user_id
        WHERE o.user_id = ? AND o.operation_type IN ('buy', 'deposit', 'sell', 'withdrawal')
          AND a.account_type = 'investment' AND COALESCE(a.is_investment_dashboard, 0) = 1
          AND o.operation_date >= ? AND o.operation_date < ?
    ''', (user_id, *month_date_range(months))).fetchall():
        amount = convert_amount(db, row['amount'] or 0, row['currency'], base_currency)
        if row['operation_type'] in ('sell', 'withdrawal'):
            amount = -amount
        entry = classes.setdefault(row['asset_class'], {
            'name': row['asset_class'], 'hint': None, 'total': 0.0, 'by_holding': defaultdict(float),
        })
        entry['total'] += amount
        entry['by_holding'][row['asset_name']] += amount

    destinations = [entry for entry in classes.values() if abs(entry['total']) >= 0.005]
    kept = savings - sum(entry['total'] for entry in classes.values())
    destinations.append({'name': 'Kept as cash', 'total': kept, 'by_holding': {},
                         'hint': 'Not invested: it stays in your accounts' if kept >= 0
                         else 'More was invested than saved: the rest came out of your cash'})
    for entry in destinations:
        entry['monthly_avg'] = entry['total'] / len(months)
        entry['savings_pct'] = entry['total'] / savings * 100 if savings > 0 else None
        entry['liquid'] = entry['name'] in LIQUID_ASSET_CLASSES
        entry['holdings'] = [name for name, total in sorted(entry.pop('by_holding').items(), key=lambda item: -item[1])
                             if abs(total) >= 0.005]
    return sorted(destinations, key=lambda entry: entry['total'], reverse=True)


def get_account_current_balance(db, user_id, account_id):
    """Opening balance plus the signed amounts of the account's transactions."""
    row = db.execute('''
        SELECT COALESCE((SELECT opening_balance FROM accounts WHERE id = ? AND user_id = ?), 0)
             + COALESCE(SUM(CASE WHEN transaction_type = 'expense' THEN -amount
                                 ELSE amount END), 0) AS current_balance
        FROM transactions
        WHERE user_id = ? AND account_id = ?
    ''', (account_id, user_id, user_id, account_id)).fetchone()
    return float(row['current_balance']) if row else 0.0


class FormInputError(ValueError):
    """Invalid user input in a posted form; shown as a flash message."""


FORM_NUMBER_RE = re.compile(r'[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?')


def form_amount(field, label, default=None):
    """Parse a numeric form field, rejecting text, NaN and infinity."""
    raw = (request.form.get(field) or '').strip()
    if not raw:
        if default is not None:
            return default
        raise FormInputError(f'{label} is required.')
    try:
        # <input type=number> always submits a plain '.' decimal: "2.500" is 2.5,
        # which the bank-statement parser would read as 2500 (thousands).
        value = float(raw) if FORM_NUMBER_RE.fullmatch(raw) else parse_amount_string(raw)
    except ValueError:
        raise FormInputError(f'{label} must be a number.')
    if value != value or value in (float('inf'), float('-inf')):
        raise FormInputError(f'{label} must be a finite number.')
    return value


@app.errorhandler(FormInputError)
def handle_form_input_error(error):
    flash(str(error), 'danger')
    # Relative: behind a TLS proxy request.url is http://..., which form-action 'self' blocks.
    return redirect(request.full_path.rstrip('?'))


def parse_decimal_field(raw_value, field_name, quantize_to=None):
    try:
        value = Decimal(str(raw_value if raw_value is not None else '0').strip() or '0')
    except (InvalidOperation, ValueError):
        raise ValueError(f'{field_name} must be numeric.')
    if not value.is_finite():
        raise ValueError(f'{field_name} must be a finite number.')

    if quantize_to is not None:
        try:
            value = value.quantize(quantize_to)
        except InvalidOperation:  # too many digits for the precision (1e20 and up)
            raise ValueError(f'{field_name} is too large.')
    return value


def get_holding_value_components(holding):
    if holding['asset_class'] in TOTAL_VALUE_CLASSES:
        current_value = Decimal(str(holding['current_price'] or 0)).quantize(DECIMAL_MONEY_PLACES)
        invested_value = Decimal(str(holding['avg_cost'] or 0)).quantize(DECIMAL_MONEY_PLACES)
        return current_value, invested_value

    quantity = Decimal(str(holding['quantity'] or 0)).quantize(DECIMAL_QUANTITY_PLACES)
    current_price = Decimal(str(holding['current_price'] or 0)).quantize(DECIMAL_MONEY_PLACES)
    avg_cost = Decimal(str(holding['avg_cost'] or 0)).quantize(DECIMAL_MONEY_PLACES)
    current_value = (quantity * current_price).quantize(DECIMAL_MONEY_PLACES)
    invested_value = (quantity * avg_cost).quantize(DECIMAL_MONEY_PLACES)
    return current_value, invested_value


def trade_price_or_current(db, holding, trade_date, trade_price):
    """Price a holding should carry after a trade: the trade price only when the
    holding has no price yet or this is its newest trade. Back-dated or imported
    historical trades must not overwrite a newer market/evolution price."""
    current = Decimal(str(holding['current_price'] or 0)).quantize(DECIMAL_MONEY_PLACES)
    if current <= 0:
        return trade_price
    # A reinvested dividend buys shares at a price too, so it counts as a trade.
    latest_trade = db.execute(
        '''SELECT MAX(operation_date) FROM investment_operations
           WHERE holding_id = ?
             AND (operation_type IN ('buy', 'sell') OR (operation_type = 'dividend' AND is_reinvested = 1))''',
        (holding['id'],),
    ).fetchone()[0]
    if latest_trade is None or (trade_date or '') >= latest_trade:
        return trade_price
    return current


def get_net_contributions(db, user_id, holding_id, after_date, until_date=None):
    """Money put into a holding (deposits + buys - sell proceeds - withdrawals) dated
    after after_date (exclusive) and up to until_date (inclusive, open-ended if None)."""
    params = [user_id, holding_id, after_date or '']
    until_filter = ''
    if until_date:
        until_filter = 'AND operation_date <= ?'
        params.append(until_date)
    row = db.execute(
        f'''SELECT COALESCE(SUM(CASE WHEN operation_type IN ('deposit', 'buy') THEN amount
                                     WHEN operation_type IN ('sell', 'withdrawal') THEN -amount
                                     ELSE 0 END), 0) AS total
            FROM investment_operations
            WHERE user_id = ? AND holding_id = ? AND operation_date > ? {until_filter}''',
        tuple(params),
    ).fetchone()
    return Decimal(str(row['total'] or 0)).quantize(DECIMAL_MONEY_PLACES)


def get_latest_valuation(db, user_id, holding_id, on_or_before=None, before=None):
    params = [user_id, holding_id]
    date_filter = ''
    if on_or_before:
        date_filter = 'AND valuation_date <= ?'
        params.append(on_or_before)
    elif before:
        date_filter = 'AND valuation_date < ?'
        params.append(before)
    return db.execute(
        f'''SELECT valuation_date, total_value
            FROM investment_valuations
            WHERE user_id = ? AND holding_id = ? {date_filter}
            ORDER BY valuation_date DESC, id DESC
            LIMIT 1''',
        tuple(params),
    ).fetchone()


def get_holding_base_value(db, user_id, holding, as_of_date=None):
    """Value the holding would have at as_of_date with zero return: the last
    valuation up to that date plus money contributed since. Without any valuation,
    the holding's current value."""
    latest = get_latest_valuation(db, user_id, holding['id'], on_or_before=as_of_date)
    if latest:
        start = Decimal(str(latest['total_value'] or 0)).quantize(DECIMAL_MONEY_PLACES)
        contributions = get_net_contributions(db, user_id, holding['id'], latest['valuation_date'], as_of_date)
        return (start + contributions).quantize(DECIMAL_MONEY_PLACES)

    current_value, _ = get_holding_value_components(holding)
    return current_value


def get_valuation_tracked_ytd(db, user_id, holding, current_value, year):
    """Year-to-date return of an evolution-tracked holding (Mintos, fixed income):
    current value minus (last valuation before this year + contributions since).
    None when the holding has no valuation before this year."""
    start = get_latest_valuation(db, user_id, holding['id'], before=f'{year}-01-01')
    if not start:
        return None
    start_value = Decimal(str(start['total_value'] or 0)).quantize(DECIMAL_MONEY_PLACES)
    contributions = get_net_contributions(db, user_id, holding['id'], start['valuation_date'])
    return current_value - (start_value + contributions)


def get_average_invested_capital(db, user_id, holding_id, start_date, end_date, start_value=Decimal(0)):
    """Money a holding had at work on average between start_date and end_date (the
    Modified Dietz denominator): start_value plus each deposit/withdrawal in the period
    weighted by the share of the period it stayed invested. Dividing a return by it
    instead of by the money in the holding today keeps a fund that most money has
    already left from showing an inflated %. None when the period or the capital is empty."""
    flows = []
    for row in db.execute(
        '''SELECT operation_type, amount, operation_date FROM investment_operations
           WHERE user_id = ? AND holding_id = ? AND operation_date >= ? AND operation_date <= ?
             AND operation_type IN ('deposit', 'buy', 'sell', 'withdrawal')''',
        (user_id, holding_id, start_date, end_date),
    ).fetchall():
        amount = Decimal(str(row['amount'] or 0))
        flows.append((row['operation_date'], -amount if row['operation_type'] in ('sell', 'withdrawal') else amount))
    return time_weighted_capital(start_value, flows, start_date, end_date)


def time_weighted_capital(start_value, flows, start_date, end_date):
    """start_value plus each (date, signed amount) flow weighted by the share of
    [start_date, end_date] left after it; None for an empty period or capital."""
    start = datetime.strptime(start_date, '%Y-%m-%d')
    end = datetime.strptime(end_date, '%Y-%m-%d')
    period_days = (end - start).days
    if period_days <= 0:
        return None
    capital = start_value
    for flow_date, amount in flows:
        capital += amount * (end - datetime.strptime(flow_date[:10], '%Y-%m-%d')).days / period_days
    return capital if capital > 0 else None


def get_average_account_balance(db, user_id, account_id, start_date, end_date):
    """Average balance of a cash account between two dates (same weighting as
    get_average_invested_capital): the balance before start_date plus every
    transaction in the period, weighted by how long it stayed in the account."""
    opening = db.execute('SELECT opening_balance FROM accounts WHERE id = ? AND user_id = ?',
                         (account_id, user_id)).fetchone()
    signed = "CASE transaction_type WHEN 'income' THEN amount WHEN 'expense' THEN -amount ELSE amount END"
    before = db.execute(
        f'SELECT COALESCE(SUM({signed}), 0) FROM transactions WHERE user_id = ? AND account_id = ? AND date < ?',
        (user_id, account_id, start_date),
    ).fetchone()[0]
    flows = [
        (row['date'], Decimal(str(row['amount'])))
        for row in db.execute(
            f'''SELECT date, {signed} AS amount FROM transactions
                WHERE user_id = ? AND account_id = ? AND date >= ? AND date <= ?''',
            (user_id, account_id, start_date, end_date),
        ).fetchall()
    ]
    start_value = Decimal(str((opening['opening_balance'] if opening else 0) or 0)) + Decimal(str(before))
    return time_weighted_capital(start_value, flows, start_date, end_date)


def get_linked_cash_return_bases(db, user_id, account_id, year):
    """(all-time, year-to-date) average balance of a linked cash account, from its
    first transaction (or 1 January) until today."""
    first = db.execute('SELECT MIN(date) FROM transactions WHERE user_id = ? AND account_id = ?',
                       (user_id, account_id)).fetchone()[0]
    if not first:
        return None
    today = datetime.now().strftime('%Y-%m-%d')
    first = first[:10]
    return (get_average_account_balance(db, user_id, account_id, first, today),
            get_average_account_balance(db, user_id, account_id, max(first, f'{year}-01-01'), today))


def get_total_value_return_bases(db, user_id, holding, year):
    """(all-time, year-to-date) average invested capital of a total-value holding
    (Mintos, money market fund), measured up to its newest valuation or movement.
    None for a holding without movements (valued by hand)."""
    first_flow, last_flow = db.execute(
        '''SELECT MIN(operation_date), MAX(operation_date) FROM investment_operations
           WHERE user_id = ? AND holding_id = ? AND operation_type IN ('deposit', 'withdrawal')''',
        (user_id, holding['id']),
    ).fetchone()
    if not first_flow:
        return None
    latest = get_latest_valuation(db, user_id, holding['id'])
    end_date = max(last_flow, latest['valuation_date'] if latest else '')[:10]
    all_time = get_average_invested_capital(db, user_id, holding['id'], first_flow[:10], end_date)

    year_start = f'{year}-01-01'
    if first_flow >= year_start:
        return all_time, all_time
    # Value at the turn of the year: the last valuation before it (or nothing) plus
    # the money that came in between, at zero return.
    before = get_latest_valuation(db, user_id, holding['id'], before=year_start)
    start_value = get_net_contributions(db, user_id, holding['id'], before['valuation_date'] if before else '',
                                        f'{int(year) - 1}-12-31')
    if before:
        start_value += Decimal(str(before['total_value'] or 0))
    return all_time, get_average_invested_capital(db, user_id, holding['id'], year_start, end_date, start_value)


def get_linked_cash_components(db, user_id, holding, year):
    """For a holding linked to a cash account: (value, cost basis, currency, interest
    this year). The value is the account's balance and the cost basis that balance
    less the interest it earned (income in the holding's linked category), so the
    return is the interest. None for any other holding."""
    keys = holding.keys()
    if 'linked_account_id' not in keys or not holding['linked_account_id']:
        return None
    account = db.execute('SELECT currency FROM accounts WHERE id = ? AND user_id = ?',
                         (holding['linked_account_id'], user_id)).fetchone()
    if not account:
        return None
    value = Decimal(str(get_account_current_balance(db, user_id, holding['linked_account_id'])))
    interest = interest_year = Decimal(0)
    if holding['linked_category_id']:
        row = db.execute(
            '''SELECT COALESCE(SUM(amount), 0) AS total,
                      COALESCE(SUM(CASE WHEN strftime('%Y', date) = ? THEN amount ELSE 0 END), 0) AS year_total
               FROM transactions
               WHERE user_id = ? AND account_id = ? AND category_id = ? AND transaction_type = 'income' ''',
            (year, user_id, holding['linked_account_id'], holding['linked_category_id']),
        ).fetchone()
        interest, interest_year = Decimal(str(row['total'])), Decimal(str(row['year_total']))
    value = value.quantize(DECIMAL_MONEY_PLACES)
    return value, (value - interest).quantize(DECIMAL_MONEY_PLACES), account['currency'], interest_year


def is_investment_portfolio(account):
    """An account that only groups holdings on the Investments page (managed there):
    its value lives in its holdings, so cash-account lists leave it out."""
    return account['account_type'] == 'investment' and bool(account['is_investment_dashboard'])


def get_investment_accounts(db, user_id):
    return db.execute(
        '''SELECT *
           FROM accounts
           WHERE user_id = ?
             AND account_type = 'investment'
             AND COALESCE(is_investment_dashboard, 0) = 1
           ORDER BY name''',
        (user_id,),
    ).fetchall()


def build_investment_dashboard_data(db, user_id, base_currency):
    holdings = db.execute(
        '''SELECT h.*, a.name AS account_name, a.income_profile AS account_income_profile, a.currency AS account_currency
           FROM investment_holdings h
           JOIN accounts a ON a.id = h.account_id
           WHERE h.user_id = ?
             AND a.user_id = ?
             AND a.account_type = 'investment'
             AND COALESCE(a.is_investment_dashboard, 0) = 1
           ORDER BY h.asset_name''',
        (user_id, user_id),
    ).fetchall()

    total_portfolio_value = 0.0
    invested_capital = 0.0
    allocation_map = defaultdict(float)
    normalized_holdings = []
    current_year = datetime.now().strftime('%Y')

    operation_rows = db.execute(
        '''SELECT holding_id, operation_type, amount, realized_gain, currency, operation_date
           FROM investment_operations
           WHERE user_id = ?
             AND holding_id IS NOT NULL''',
        (user_id,),
    ).fetchall()

    all_time_map = defaultdict(float)
    yearly_map = defaultdict(float)
    for op in operation_rows:
        contribution = 0.0
        if op['operation_type'] == 'dividend':
            contribution = convert_amount(db, op['amount'] or 0, op['currency'], base_currency)
        elif op['operation_type'] == 'sell':
            contribution = convert_amount(db, op['realized_gain'] or 0, op['currency'], base_currency)

        if contribution == 0:
            continue

        holding_id = op['holding_id']
        all_time_map[holding_id] += contribution
        if (op['operation_date'] or '')[:4] == current_year:
            yearly_map[holding_id] += contribution

    for row in holdings:
        linked = get_linked_cash_components(db, user_id, row, current_year)
        if linked:
            current_value_dec, cost_basis_dec, value_currency, linked_interest_year = linked
        else:
            current_value_dec, cost_basis_dec = get_holding_value_components(row)
            value_currency, linked_interest_year = row['currency'], None
        current_value = float(current_value_dec)
        cost_basis = float(cost_basis_dec)
        converted_current = convert_amount(db, current_value, value_currency, base_currency)
        converted_cost = convert_amount(db, cost_basis, value_currency, base_currency)

        total_portfolio_value += converted_current
        invested_capital += converted_cost
        allocation_map[row['asset_class']] += converted_current

        item = dict(row)
        item['current_value'] = round(current_value, 2)
        item['cost_basis'] = round(cost_basis, 2)
        item['unrealized_gain'] = round(current_value - cost_basis, 2)
        item['invested_value_base'] = round(converted_cost, 2)
        item['current_value_base'] = round(converted_current, 2)
        item['unrealized_gain_base'] = round(converted_current - converted_cost, 2)

        # Evolution returns are already inside current value (valuations move the
        # price), so only cash dividends and realized sells are added on top.
        total_return_abs_base = item['unrealized_gain_base'] + float(all_time_map[row['id']])
        item['total_return_abs_base'] = round(total_return_abs_base, 2)
        item['total_return_pct'] = round(total_return_abs_base / converted_cost * 100, 6) if converted_cost > 0 else None

        created_year = (row['created_at'] or '')[:4]
        if linked:
            ytd_return_base = (convert_amount(db, float(linked_interest_year), value_currency, base_currency)
                               + float(yearly_map[row['id']]))
        elif row['asset_class'] in VALUATION_TRACKED_CLASSES:
            ytd_native = get_valuation_tracked_ytd(db, user_id, row, current_value_dec, current_year)
            if ytd_native is None:
                # No valuation before this year: the whole history is this year's.
                ytd_return_base = total_return_abs_base
            else:
                ytd_return_base = convert_amount(db, ytd_native, row['currency'], base_currency) + float(yearly_map[row['id']])
        else:
            ytd_return_base = float(yearly_map[row['id']])
            # If a holding was created this year and has no explicit yearly return rows,
            # use current total return as the YTD proxy.
            if abs(ytd_return_base) < 1e-12 and created_year == current_year:
                ytd_return_base = total_return_abs_base
        item['ytd_return_base'] = round(ytd_return_base, 2)
        item['ytd_return_pct'] = round(ytd_return_base / converted_cost * 100, 6) if converted_cost > 0 else None
        bases = None
        if linked:
            bases = get_linked_cash_return_bases(db, user_id, row['linked_account_id'], current_year)
        elif row['asset_class'] in TOTAL_VALUE_CLASSES:
            bases = get_total_value_return_bases(db, user_id, row, current_year)
        if bases:
            # Money moves in and out of these all the time: measure the % against the
            # money they had on average, not the balance left today.
            for pct_key, return_key, basis in zip(
                ('total_return_pct', 'ytd_return_pct'), ('total_return_abs_base', 'ytd_return_base'), bases,
            ):
                basis_base = convert_amount(db, float(basis), value_currency, base_currency) if basis else 0
                item[pct_key] = round(item[return_key] / basis_base * 100, 6) if basis_base > 0 else None
        normalized_holdings.append(item)

    unrealized_gain = total_portfolio_value - invested_capital
    total_return = sum(item['total_return_abs_base'] for item in normalized_holdings)
    ytd_return = sum(item['ytd_return_base'] for item in normalized_holdings)
    for item in normalized_holdings:
        item['weight_pct'] = (item['current_value_base'] / total_portfolio_value * 100
                              if total_portfolio_value > 0 else 0.0)
    normalized_holdings.sort(key=lambda item: item['current_value_base'], reverse=True)

    # Same accounts as the holdings above (an operation goes by its holding's current
    # account, so a moved holding keeps its returns): operations of accounts kept off
    # the investment dashboard must not inflate its Realized and Dividends totals.
    realized_gain = sum(
        convert_amount(db, row['realized_gain'] or 0, row['currency'], base_currency)
        for row in db.execute(
            '''SELECT o.realized_gain, o.currency
               FROM investment_operations o
               LEFT JOIN investment_holdings h ON h.id = o.holding_id
               JOIN accounts a ON a.id = COALESCE(h.account_id, o.account_id)
               WHERE o.user_id = ? AND o.operation_type = 'sell'
                 AND a.account_type = 'investment' AND COALESCE(a.is_investment_dashboard, 0) = 1''',
            (user_id,),
        ).fetchall()
    )

    current_month = datetime.now().strftime('%Y-%m')
    current_year = datetime.now().strftime('%Y')
    dividend_rows = db.execute(
        '''SELECT o.amount, o.currency, o.operation_date
           FROM investment_operations o
           LEFT JOIN investment_holdings h ON h.id = o.holding_id
           JOIN accounts a ON a.id = COALESCE(h.account_id, o.account_id)
           WHERE o.user_id = ? AND o.operation_type = 'dividend'
             AND a.account_type = 'investment' AND COALESCE(a.is_investment_dashboard, 0) = 1''',
        (user_id,),
    ).fetchall()

    dividend_mtd = 0.0
    dividend_ytd = 0.0
    for row in dividend_rows:
        converted = convert_amount(db, row['amount'], row['currency'], base_currency)
        row_month = (row['operation_date'] or '')[:7]
        row_year = (row['operation_date'] or '')[:4]
        if row_month == current_month:
            dividend_mtd += converted
        if row_year == current_year:
            dividend_ytd += converted

    allocation_data = sorted(
        (
            {
                'asset_class': key,
                'total': value,
            }
            for key, value in allocation_map.items()
            if value > 0
        ),
        key=lambda item: item['total'],
        reverse=True,
    )

    snapshot_rows = db.execute(
        '''SELECT snapshot_date, total_value, currency
           FROM investment_snapshots
           WHERE user_id = ?
           ORDER BY snapshot_date ASC''',
        (user_id,),
    ).fetchall()

    performance_points = []
    for row in snapshot_rows:
        performance_points.append(
            {
                'date': row['snapshot_date'],
                'value': convert_amount(db, row['total_value'], row['currency'], base_currency),
            }
        )

    recent_operations = db.execute(
        '''SELECT o.*, h.asset_name, a.name AS account_name
           FROM investment_operations o
           LEFT JOIN investment_holdings h ON h.id = o.holding_id
           JOIN accounts a ON a.id = o.account_id
           WHERE o.user_id = ?
           ORDER BY o.operation_date DESC, o.id DESC
           LIMIT 15''',
        (user_id,),
    ).fetchall()

    return {
        'holdings': normalized_holdings,
        'allocation_data': allocation_data,
        'performance_points': performance_points,
        'recent_operations': recent_operations,
        'total_portfolio_value': total_portfolio_value,
        'invested_capital': invested_capital,
        'unrealized_gain': unrealized_gain,
        # Unrealized + realized + dividends of every holding, on the money in them now.
        'total_return': total_return,
        'total_return_pct': total_return / invested_capital * 100 if invested_capital > 0 else None,
        'ytd_return': ytd_return,
        'ytd_return_pct': ytd_return / invested_capital * 100 if invested_capital > 0 else None,
        'realized_gain': realized_gain,
        'dividend_mtd': dividend_mtd,
        'dividend_ytd': dividend_ytd,
    }


def record_portfolio_history(db, user_id, base_currency, investment_data):
    """Today's portfolio value and invested capital, one row a day (the day's last look
    wins), so their evolution can be charted. Not recorded while a rate is missing: the
    1:1 fallback would store a wrong value."""
    if not investment_data['holdings'] or g.get('missing_rates'):
        return
    db.execute(
        '''INSERT INTO portfolio_history (user_id, snapshot_date, total_value, invested_value, currency)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT (user_id, snapshot_date) DO UPDATE SET
               total_value = excluded.total_value, invested_value = excluded.invested_value,
               currency = excluded.currency''',
        (user_id, datetime.now().strftime('%Y-%m-%d'), round(investment_data['total_portfolio_value'], 2),
         round(investment_data['invested_capital'], 2), base_currency),
    )
    db.commit()


def portfolio_history_points(db, user_id, base_currency):
    """[{date, value, invested}] of portfolio_history in base currency, oldest first."""
    return [
        {
            'date': row['snapshot_date'],
            'value': convert_amount(db, row['total_value'], row['currency'], base_currency),
            'invested': convert_amount(db, row['invested_value'], row['currency'], base_currency),
        }
        for row in db.execute(
            '''SELECT snapshot_date, total_value, invested_value, currency FROM portfolio_history
               WHERE user_id = ? ORDER BY snapshot_date''',
            (user_id,),
        )
    ]


# User class for Flask-Login
class User(UserMixin):
    def __init__(self, id, username, email, session_token=None):
        self.id = id
        self.username = username
        self.email = email
        self.session_token = session_token

    def get_id(self):
        # "<id>:<token>": load_user rejects the cookie once the token is rotated.
        return f'{self.id}:{self.session_token}'


def user_from_row(row):
    return User(row['id'], row['username'], row['email'], row['session_token'])


def rotate_session_token(db, user_id):
    token = secrets.token_hex(16)
    db.execute('UPDATE users SET session_token = ? WHERE id = ?', (token, user_id))
    db.commit()
    return token


@login_manager.user_loader
def load_user(user_id):
    raw_id, _, token = str(user_id).partition(':')
    if not raw_id.isdigit() or not token:
        return None
    user = get_db().execute('SELECT * FROM users WHERE id = ?', (int(raw_id),)).fetchone()
    if user and user['session_token'] and hmac.compare_digest(user['session_token'].encode(), token.encode()):
        return user_from_row(user)
    return None


# Failed logins per client address: after LOGIN_MAX_FAILURES within the window,
# further attempts are refused until it passes (local brute force).
LOGIN_MAX_FAILURES = 5
LOGIN_FAILURE_WINDOW_SECONDS = 15 * 60
LOGIN_FAILURES = {}
LOGIN_FAILURES_LOCK = threading.Lock()
PASSWORD_MIN_LENGTH = 8
# Checked when the username doesn't exist, so both cases take the same time.
DUMMY_PASSWORD_HASH = hash_password(secrets.token_hex(16))


def reserve_login_attempt(key):
    """Count this attempt up front (parallel guesses can't slip past the limit).
    Returns False when the limit is reached."""
    cutoff = time.monotonic() - LOGIN_FAILURE_WINDOW_SECONDS
    with LOGIN_FAILURES_LOCK:
        attempts = [stamp for stamp in LOGIN_FAILURES.get(key, []) if stamp > cutoff]
        if len(attempts) >= LOGIN_MAX_FAILURES:
            LOGIN_FAILURES[key] = attempts
            return False
        attempts.append(time.monotonic())
        LOGIN_FAILURES[key] = attempts
        return True


def clear_login_attempts(key):
    with LOGIN_FAILURES_LOCK:
        LOGIN_FAILURES.pop(key, None)


# Authentication routes
def registration_open():
    if app.config['REGISTRATION_ENABLED']:
        return True
    return get_db().execute('SELECT 1 FROM users LIMIT 1').fetchone() is None


def safe_next_url(target):
    """Only allow same-site relative redirects after login, to a page that answers
    GET and is not a whole-data download: flask-login also records POST-only
    targets (a Delete button hit with an expired session), and a link from another
    site must not turn signing in into a /export/database download."""
    if not target or not target.startswith('/') or target.startswith('//') or '\\' in target:
        return None
    # urlsplit silently drops tab/CR/LF (and the returned target would then break the
    # Location header); flask-login's next never has whitespace or control characters.
    if any(ord(char) <= 0x20 or ord(char) == 0x7f for char in target):
        return None
    parts = urlsplit(target)
    if parts.scheme or parts.netloc:
        return None
    # Routing doesn't resolve dot segments but browsers do: /static/<path> would match
    # /static/../export/database, which the browser then requests as /export/database.
    if any(segment in ('.', '..') for segment in unquote(parts.path).split('/')):
        return None
    try:
        # The literal path, as routed: percent-encoded or dot-segment spellings of
        # an /export/ URL match no rule and are refused too.
        rule, _ = app.url_map.bind('localhost').match(parts.path, method='GET', return_rule=True)
    except HTTPException:  # NotFound, MethodNotAllowed, RequestRedirect
        return None
    if rule.rule.startswith(CROSS_SITE_BLOCKED_GET_PREFIXES):
        return None
    return target


app.jinja_env.globals['registration_open'] = registration_open


@app.route('/register', methods=['GET', 'POST'])
def register():
    if not registration_open():
        flash('Registration is currently disabled.', 'warning')
        return redirect(url_for('login'))
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))

    if request.method == 'POST':
        username = request.form['username'].strip()
        email = request.form['email'].strip().lower()
        password = request.form['password']
        confirm_password = request.form['confirm_password']

        db = get_db()
        error = None

        if not username:
            error = 'Username is required.'
        elif not email:
            error = 'Email is required.'
        elif not password:
            error = 'Password is required.'
        elif password != confirm_password:
            error = 'Passwords do not match.'
        elif len(password) < PASSWORD_MIN_LENGTH:
            error = f'Password must be at least {PASSWORD_MIN_LENGTH} characters.'

        if error is None:
            password_hash = hash_password(password)
            # Write lock before re-checking, so two concurrent sign-ups can't
            # both pass the "no user yet" check.
            if db.in_transaction:
                db.commit()
            db.execute('BEGIN IMMEDIATE')
            if not registration_open():
                error = 'Registration is currently disabled.'
            elif db.execute('SELECT id FROM users WHERE username = ?', (username,)).fetchone():
                error = 'Username already exists.'
            elif db.execute('SELECT id FROM users WHERE email = ?', (email,)).fetchone():
                error = 'Email already registered.'
            if error is not None:
                db.rollback()
            else:
                cursor = db.execute(
                    'INSERT INTO users (username, email, password_hash) VALUES (?, ?, ?)',
                    (username, email, password_hash)
                )
                db.commit()
                user_id = cursor.lastrowid
                create_default_categories(user_id)
                flash('Registration successful! Please log in.', 'success')
                return redirect(url_for('login'))

        flash(error, 'danger')

    return render_template('register.html', password_min_length=PASSWORD_MIN_LENGTH)


def complete_login(db, user):
    """Start a fresh session (no fixation) with the user's current token."""
    token = user['session_token'] or rotate_session_token(db, user['id'])
    session.clear()
    session.permanent = True
    login_user(User(user['id'], user['username'], user['email'], token))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))

    if request.method == 'POST':
        username = request.form['username'].strip()
        password = request.form['password']
        # Per username too, so guesses at made-up names don't lock the owner out.
        throttle_key = ('login', request.remote_addr or 'unknown', username.lower())
        if not reserve_login_attempt(throttle_key):
            flash('Too many failed logins. Wait 15 minutes and try again.', 'danger')
            return render_template('login.html'), 429

        db = get_db()
        user = db.execute('SELECT * FROM users WHERE username = ?', (username,)).fetchone()
        valid = check_password_hash(user['password_hash'] if user else DUMMY_PASSWORD_HASH, password)

        if user and valid:
            clear_login_attempts(throttle_key)
            complete_login(db, user)
            next_page = safe_next_url(request.args.get('next'))
            return redirect(next_page or url_for('dashboard'))

        flash('Invalid username or password.', 'danger')

    return render_template('login.html')


@app.route('/logout', methods=['POST'])
@login_required
def logout():
    # Rotating the token also kills any copy of this cookie (other browsers, stolen).
    rotate_session_token(get_db(), current_user.id)
    logout_user()
    session.clear()
    flash('You have been logged out.', 'info')
    return redirect(url_for('login'))


@app.route('/options/password', methods=['POST'])
@login_required
def change_password():
    db = get_db()
    user = db.execute('SELECT * FROM users WHERE id = ?', (current_user.id,)).fetchone()
    current_password = request.form.get('current_password', '')
    new_password = request.form.get('new_password', '')
    throttle_key = ('password', user['id'])
    # The new-password checks come first and use no attempt: they reveal nothing
    # about the current password, so typos there must not lock you out.
    if len(new_password) < PASSWORD_MIN_LENGTH:
        flash(f'The new password must be at least {PASSWORD_MIN_LENGTH} characters.', 'danger')
    elif new_password != request.form.get('confirm_password', ''):
        flash('The new passwords do not match.', 'danger')
    elif not reserve_login_attempt(throttle_key):
        flash('Too many wrong passwords. Wait 15 minutes and try again.', 'danger')
    elif not check_password_hash(user['password_hash'], current_password):
        flash('Current password is incorrect.', 'danger')
    else:
        clear_login_attempts(throttle_key)
        db.execute('UPDATE users SET password_hash = ? WHERE id = ?', (hash_password(new_password), user['id']))
        rotate_session_token(db, user['id'])
        # Other sessions are now invalid; keep this one by logging in again.
        complete_login(db, db.execute('SELECT * FROM users WHERE id = ?', (user['id'],)).fetchone())
        flash('Password changed. Every other session was signed out.', 'success')
    return redirect(url_for('options'))


# Main routes
@app.route('/')
def index():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    return redirect(url_for('login'))


@app.route('/health')
def health_check():
    """Health check endpoint for Docker/load balancer (public: reveals nothing else)."""
    return jsonify({'status': 'healthy'})


@app.route('/dashboard')
@login_required
def dashboard():
    """The overview: what comes in, goes out and is saved, and how the money is invested."""
    db = get_db()
    uid = current_user.id
    base_currency = get_user_base_currency(uid)
    ensure_daily_rates(db, base_currency)

    accounts = [
        acc for acc in get_accounts_with_balances(db, uid)
        if not acc['hidden_from_dashboard'] and not is_investment_portfolio(acc)
    ]
    counted_ids = {acc['id'] for acc in accounts}
    investment_data = build_investment_dashboard_data(db, uid, base_currency)
    record_portfolio_history(db, uid, base_currency, investment_data)
    # Money market funds are liquidity too (a linked one is its account, already there).
    liquid_funds = [item for item in investment_data['holdings']
                    if item['asset_class'] in LIQUID_ASSET_CLASSES and item['current_value']
                    and item['linked_account_id'] not in counted_ids]

    # Liquidity: the cash accounts and liquid funds, by currency and in base currency, largest first.
    cash_by_currency = {}
    for currency, amount in ([(acc['currency'], acc['calculated_balance'] or 0) for acc in accounts]
                             + [(item['currency'], item['current_value']) for item in liquid_funds]):
        entry = cash_by_currency.setdefault(currency, {'currency': currency, 'amount': 0.0, 'base': 0.0})
        entry['amount'] += amount
        entry['base'] += convert_amount(db, amount, currency, base_currency)
    cash_by_currency = sorted(cash_by_currency.values(), key=lambda entry: entry['base'], reverse=True)
    cash_balance = sum(entry['base'] for entry in cash_by_currency)

    current_month = datetime.now().strftime('%Y-%m')
    period = cash_flow_period(db, uid, '12m', current_month)
    chart_data = monthly_cash_flow(db, uid, base_currency, period['chart_months'])
    year_summary = cash_flow_summary([row for row in chart_data if row['month'] in period['months']])
    # The last 3 complete months, next to the year's averages: lie within the chart's months.
    recent_period = cash_flow_period(db, uid, '3m', current_month)
    recent_summary = cash_flow_summary([row for row in chart_data if row['month'] in recent_period['months']])
    this_month = monthly_cash_flow(db, uid, base_currency, [current_month])[0]
    spending = category_totals(db, uid, base_currency, period['months'])
    split = income_split(year_summary, spending)

    # A holding linked to a cash account is worth that account's balance, and a liquid
    # fund is in liquidity too: the cash total already holds both, so count them once.
    counted_twice = sum(item['current_value_base'] for item in investment_data['holdings']
                        if item['linked_account_id'] in counted_ids) \
        + sum(item['current_value_base'] for item in liquid_funds)

    return render_template('dashboard.html',
                           accounts=accounts,
                           liquid_funds=liquid_funds,
                           cash_balance=cash_balance,
                           cash_by_currency=cash_by_currency,
                           net_worth=cash_balance + investment_data['total_portfolio_value'] - counted_twice,
                           period=period,
                           chart_data=chart_data,
                           year_summary=year_summary,
                           recent_summary=recent_summary,
                           this_month=this_month,
                           spending=spending,
                           split=split,
                           liquidity_months=liquidity_in_months(cash_balance, year_summary, split),
                           savings=savings_destinations(db, uid, base_currency, period['months'],
                                                        year_summary['savings']),
                           investments=investment_data,
                           top_holdings=[item for item in investment_data['holdings']
                                         if item['current_value_base'] > 0][:6],
                           history_points=portfolio_history_points(db, uid, base_currency),
                           current_month=current_month,
                           base_currency=base_currency)


# Account routes
@app.route('/accounts')
@login_required
def accounts():
    db = get_db()
    accounts = [
        acc for acc in get_accounts_with_balances(db, current_user.id)
        if not is_investment_portfolio(acc)
    ]
    # Accounts hidden from the dashboard (closed ones, like the archived banks') go last.
    return render_template('accounts.html',
                         accounts=[acc for acc in accounts if not acc['hidden_from_dashboard']],
                         hidden_accounts=[acc for acc in accounts if acc['hidden_from_dashboard']])


@app.route('/accounts/add', methods=['GET', 'POST'])
@login_required
def add_account():
    if request.method == 'POST':
        name = request.form['name'].strip()
        account_type = request.form['account_type']
        initial_balance = form_amount('initial_balance', 'Initial balance', default=0.0)
        currency = normalize_currency(request.form.get('currency') or get_user_base_currency(current_user.id))

        if not name:
            flash('Account name is required.', 'danger')
            return render_template('account_form.html', account=None)

        db = get_db()
        # The opening balance is part of the account, not an income/expense row.
        db.execute(
            'INSERT INTO accounts (user_id, name, account_type, opening_balance, currency) VALUES (?, ?, ?, ?, ?)',
            (current_user.id, name, account_type, initial_balance, currency)
        )
        db.commit()
        flash('Account created successfully!', 'success')
        return redirect(url_for('accounts'))

    return render_template('account_form.html', account=None)


@app.route('/accounts/<int:account_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_account(account_id):
    db = get_db()
    account = db.execute('SELECT * FROM accounts WHERE id = ? AND user_id = ?',
                        (account_id, current_user.id)).fetchone()

    if not account:
        flash('Account not found.', 'danger')
        return redirect(url_for('accounts'))

    current_balance = get_account_current_balance(db, current_user.id, account_id)

    if request.method == 'POST':
        name = request.form['name'].strip()
        account_type = request.form['account_type']
        currency = normalize_currency(request.form.get('currency') or get_user_base_currency(current_user.id))
        opening_balance = form_amount('opening_balance', 'Opening balance', default=0.0)
        hidden = 1 if request.form.get('hidden_from_dashboard') == 'on' else 0
        if request.form.get('change_current_balance') == 'on':
            # Reach the balance the bank shows by moving the opening balance; the
            # transactions (and so the reports) stay untouched.
            target_balance = form_amount('target_current_balance', 'Target current balance')
            transactions_total = current_balance - float(account['opening_balance'] or 0)
            opening_balance = target_balance - transactions_total

        if not name:
            flash('Account name is required.', 'danger')
            return render_template('account_form.html', account=account, current_balance=current_balance)

        db.execute(
            '''UPDATE accounts SET name = ?, account_type = ?, currency = ?, opening_balance = ?,
                   hidden_from_dashboard = ?
               WHERE id = ? AND user_id = ?''',
            (name, account_type, currency, round(opening_balance, 2), hidden, account_id, current_user.id)
        )
        db.commit()
        flash('Account updated successfully!', 'success')
        return redirect(url_for('accounts'))

    return render_template('account_form.html', account=account, current_balance=current_balance)


def delete_account_with_data(db, user_id, account_id):
    """Delete an account and everything hanging off it (foreign keys are not
    enforced, so nothing else would clean these rows up)."""
    holding_ids = [row['id'] for row in db.execute(
        'SELECT id FROM investment_holdings WHERE user_id = ? AND account_id = ?', (user_id, account_id)
    )]
    for holding_id in holding_ids:
        db.execute('DELETE FROM investment_valuations WHERE user_id = ? AND holding_id = ?', (user_id, holding_id))
    # Operations of a holding that was moved to another (existing) account belong to it
    # there, and those of this account's holdings go with them wherever they were
    # recorded (holdings moved before the edit form carried their operations along).
    db.execute(
        '''UPDATE investment_operations
           SET account_id = (SELECT h.account_id FROM investment_holdings h WHERE h.id = investment_operations.holding_id)
           WHERE user_id = ? AND account_id = ?
             AND holding_id IN (SELECT h.id FROM investment_holdings h JOIN accounts a ON a.id = h.account_id
                                WHERE h.user_id = ? AND h.account_id != ?)''',
        (user_id, account_id, user_id, account_id),
    )
    db.execute(
        '''DELETE FROM investment_operations WHERE user_id = ?
           AND (account_id = ? OR holding_id IN (SELECT id FROM investment_holdings WHERE user_id = ? AND account_id = ?))''',
        (user_id, account_id, user_id, account_id),
    )
    db.execute('DELETE FROM investment_holdings WHERE user_id = ? AND account_id = ?', (user_id, account_id))
    # The other leg of a transfer stays (the money did move in that account), but
    # must stop pointing at a deleted row: editing or deleting it updates its peer.
    db.execute(
        '''UPDATE transactions SET transfer_peer_id = NULL
           WHERE user_id = ? AND transfer_peer_id IN (SELECT id FROM transactions WHERE user_id = ? AND account_id = ?)''',
        (user_id, user_id, account_id),
    )
    db.execute('DELETE FROM transactions WHERE user_id = ? AND account_id = ?', (user_id, account_id))
    db.execute('DELETE FROM accounts WHERE id = ? AND user_id = ?', (account_id, user_id))


@app.route('/accounts/<int:account_id>/delete', methods=['POST'])
@login_required
def delete_account(account_id):
    db = get_db()
    delete_account_with_data(db, current_user.id, account_id)
    db.commit()
    flash('Account deleted.', 'info')
    return redirect(url_for('accounts'))


@app.route('/investments')
@login_required
def investments():
    db = get_db()
    base_currency = get_user_base_currency(current_user.id)
    ensure_daily_rates(db, base_currency)

    investment_accounts = get_investment_accounts(db, current_user.id)
    dashboard_data = build_investment_dashboard_data(db, current_user.id, base_currency)
    record_portfolio_history(db, current_user.id, base_currency, dashboard_data)

    return render_template(
        'investments.html',
        investment_accounts=investment_accounts,
        base_currency=base_currency,
        history_points=portfolio_history_points(db, current_user.id, base_currency),
        asset_classes=INVESTMENT_ASSET_CLASSES,
        market_syncable_classes=INVESTMENT_MARKET_SYNCABLE_CLASSES,
        today=datetime.now().strftime('%Y-%m-%d'),
        **dashboard_data,
    )


@app.route('/investments/accounts/add', methods=['GET', 'POST'])
@login_required
def add_investment_account():
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        currency = normalize_currency(request.form.get('currency', 'EUR'))
        income_profile = (request.form.get('income_profile', '') or '').strip().lower()

        if not name:
            flash('Investment account name is required.', 'danger')
            return render_template('investment_account_form.html', account=None, profiles=INVESTMENT_INCOME_PROFILES)
        if currency not in SUPPORTED_CURRENCIES:
            flash('Unsupported currency.', 'danger')
            return render_template('investment_account_form.html', account=None, profiles=INVESTMENT_INCOME_PROFILES)
        if income_profile not in INVESTMENT_INCOME_PROFILES:
            flash('Please select fixed or variable income profile.', 'danger')
            return render_template('investment_account_form.html', account=None, profiles=INVESTMENT_INCOME_PROFILES)

        db = get_db()
        db.execute(
            '''INSERT INTO accounts (user_id, name, account_type, balance, currency, income_profile, is_investment_dashboard)
               VALUES (?, ?, 'investment', 0, ?, ?, 1)''',
            (current_user.id, name, currency, income_profile),
        )
        db.commit()
        flash('Investment account created successfully.', 'success')
        return redirect(url_for('investments'))

    return render_template('investment_account_form.html', account=None, profiles=INVESTMENT_INCOME_PROFILES)


@app.route('/investments/accounts/<int:account_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_investment_account(account_id):
    db = get_db()
    account = db.execute(
        '''SELECT *
           FROM accounts
           WHERE id = ?
             AND user_id = ?
             AND account_type = 'investment'
             AND COALESCE(is_investment_dashboard, 0) = 1''',
        (account_id, current_user.id),
    ).fetchone()

    if not account:
        flash('Investment account not found.', 'danger')
        return redirect(url_for('investments'))

    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        currency = normalize_currency(request.form.get('currency', 'EUR'))
        income_profile = (request.form.get('income_profile', '') or '').strip().lower()

        if not name:
            flash('Investment account name is required.', 'danger')
            return render_template('investment_account_form.html', account=account, profiles=INVESTMENT_INCOME_PROFILES)
        if currency not in SUPPORTED_CURRENCIES:
            flash('Unsupported currency.', 'danger')
            return render_template('investment_account_form.html', account=account, profiles=INVESTMENT_INCOME_PROFILES)
        if income_profile not in INVESTMENT_INCOME_PROFILES:
            flash('Please select fixed or variable income profile.', 'danger')
            return render_template('investment_account_form.html', account=account, profiles=INVESTMENT_INCOME_PROFILES)

        db.execute(
            '''UPDATE accounts
               SET name = ?, currency = ?, income_profile = ?
               WHERE id = ? AND user_id = ?''',
            (name, currency, income_profile, account_id, current_user.id),
        )
        db.commit()
        flash('Investment account updated successfully.', 'success')
        return redirect(url_for('investments'))

    return render_template('investment_account_form.html', account=account, profiles=INVESTMENT_INCOME_PROFILES)


@app.route('/investments/accounts/<int:account_id>/delete', methods=['POST'])
@login_required
def delete_investment_account(account_id):
    db = get_db()
    account = db.execute(
        '''SELECT id
           FROM accounts
           WHERE id = ?
             AND user_id = ?
             AND account_type = 'investment'
             AND COALESCE(is_investment_dashboard, 0) = 1''',
        (account_id, current_user.id),
    ).fetchone()

    if not account:
        flash('Investment account not found.', 'danger')
        return redirect(url_for('investments'))

    linked_holding_count = db.execute(
        'SELECT COUNT(*) AS c FROM investment_holdings WHERE user_id = ? AND account_id = ?',
        (current_user.id, account_id),
    ).fetchone()['c']
    if linked_holding_count:
        flash('Delete holdings in this account first.', 'warning')
        return redirect(url_for('investments'))

    delete_account_with_data(db, current_user.id, account_id)
    db.commit()
    flash('Investment account deleted.', 'info')
    return redirect(url_for('investments'))


@app.route('/investments/holdings/add', methods=['GET', 'POST'])
@login_required
def add_investment_holding():
    db = get_db()
    investment_accounts = get_investment_accounts(db, current_user.id)

    if not investment_accounts:
        flash('Create an investment account first.', 'warning')
        return redirect(url_for('add_investment_account'))

    if request.method == 'POST':
        account_id = request.form.get('account_id', type=int)
        asset_name = request.form.get('asset_name', '').strip()
        ticker = request.form.get('ticker', '').strip().upper()
        isin = normalize_isin(request.form.get('isin', ''))
        asset_class = request.form.get('asset_class', '').strip()
        currency = normalize_currency(request.form.get('currency', 'EUR'))

        try:
            quantity = parse_decimal_field(request.form.get('quantity', 0), 'Quantity', DECIMAL_QUANTITY_PLACES)
            avg_cost = parse_decimal_field(request.form.get('avg_cost', 0), 'Average cost', DECIMAL_MONEY_PLACES)
            current_price = parse_decimal_field(request.form.get('current_price', 0), 'Current price', DECIMAL_MONEY_PLACES)
        except ValueError:
            flash('Quantity and prices must be numeric.', 'danger')
            return render_holding_form(db, None, investment_accounts)

        valid_account = any(acc['id'] == account_id for acc in investment_accounts)
        if not valid_account:
            flash('Invalid investment account selected.', 'danger')
            return render_holding_form(db, None, investment_accounts)
        if not asset_name:
            flash('Asset name is required.', 'danger')
            return render_holding_form(db, None, investment_accounts)
        if asset_class not in INVESTMENT_ASSET_CLASSES:
            flash('Invalid asset class selected.', 'danger')
            return render_holding_form(db, None, investment_accounts)
        if asset_class == 'IF' and not isin:
            flash('IF holdings require an ISIN.', 'danger')
            return render_holding_form(db, None, investment_accounts)
        if asset_class in TOTAL_VALUE_CLASSES:
            quantity = Decimal('1').quantize(DECIMAL_QUANTITY_PLACES)

        if quantity < 0 or avg_cost < 0 or current_price < 0:
            flash('Quantity and prices cannot be negative.', 'danger')
            return render_holding_form(db, None, investment_accounts)

        linked_account_id, linked_category_id = holding_link_from_form(db, current_user.id)
        db.execute(
            '''INSERT INTO investment_holdings
               (user_id, account_id, asset_name, ticker, isin, asset_class, currency, quantity, avg_cost, current_price,
                linked_account_id, linked_category_id, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)''',
            (current_user.id, account_id, asset_name, ticker, isin, asset_class, currency, float(quantity), float(avg_cost),
             float(current_price), linked_account_id, linked_category_id),
        )
        db.commit()
        flash('Holding added successfully.', 'success')
        return redirect(url_for('investments'))

    return render_holding_form(db, None, investment_accounts)


def render_holding_form(db, holding, investment_accounts):
    """The add/edit holding page, with the cash accounts and income categories a
    holding can be linked to (its value then follows that account's balance)."""
    return render_template(
        'investment_holding_form.html',
        holding=holding,
        investment_accounts=investment_accounts,
        asset_classes=INVESTMENT_ASSET_CLASSES,
        cash_accounts=db.execute(
            "SELECT id, name, currency FROM accounts WHERE user_id = ? AND account_type != 'investment' ORDER BY name",
            (current_user.id,),
        ).fetchall(),
        income_categories=db.execute(
            "SELECT id, name, icon FROM categories WHERE user_id = ? AND category_type = 'income' ORDER BY name",
            (current_user.id,),
        ).fetchall(),
    )


def holding_link_from_form(db, user_id):
    """(linked_account_id, linked_category_id) posted by the holding form; ids that
    aren't the user's cash account / income category are dropped."""
    account_id = request.form.get('linked_account_id', type=int)
    category_id = request.form.get('linked_category_id', type=int)
    if account_id and not db.execute(
        "SELECT 1 FROM accounts WHERE id = ? AND user_id = ? AND account_type != 'investment'", (account_id, user_id),
    ).fetchone():
        account_id = None
    if not account_id or (category_id and not db.execute(
        "SELECT 1 FROM categories WHERE id = ? AND user_id = ? AND category_type = 'income'", (category_id, user_id),
    ).fetchone()):
        category_id = None
    return account_id, category_id


@app.route('/investments/holdings/<int:holding_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_investment_holding(holding_id):
    db = get_db()
    holding = db.execute(
        '''SELECT h.*
           FROM investment_holdings h
           JOIN accounts a ON a.id = h.account_id
           WHERE h.id = ?
             AND h.user_id = ?
             AND a.user_id = ?
             AND a.account_type = 'investment'
             AND COALESCE(a.is_investment_dashboard, 0) = 1''',
        (holding_id, current_user.id, current_user.id),
    ).fetchone()

    if not holding:
        flash('Holding not found.', 'danger')
        return redirect(url_for('investments'))

    investment_accounts = get_investment_accounts(db, current_user.id)

    if request.method == 'POST':
        account_id = request.form.get('account_id', type=int)
        asset_name = request.form.get('asset_name', '').strip()
        # The form disables the identifier a class doesn't use (the ISIN unless IF,
        # the ticker for IF), and a disabled field isn't sent: keep the stored one,
        # or the importers and the TR portfolio check lose track of the holding.
        if 'ticker' in request.form:
            ticker = request.form['ticker'].strip().upper()
        else:
            ticker = holding['ticker'] or ''
        isin = normalize_isin(request.form['isin'] if 'isin' in request.form else holding['isin'])
        asset_class = request.form.get('asset_class', '').strip()
        currency = normalize_currency(request.form.get('currency', 'EUR'))

        try:
            quantity = parse_decimal_field(request.form.get('quantity', 0), 'Quantity', DECIMAL_QUANTITY_PLACES)
            avg_cost = parse_decimal_field(request.form.get('avg_cost', 0), 'Average cost', DECIMAL_MONEY_PLACES)
            current_price = parse_decimal_field(request.form.get('current_price', 0), 'Current price', DECIMAL_MONEY_PLACES)
        except ValueError:
            flash('Quantity and prices must be numeric.', 'danger')
            return render_holding_form(db, holding, investment_accounts)

        valid_account = any(acc['id'] == account_id for acc in investment_accounts)
        if not valid_account:
            flash('Invalid investment account selected.', 'danger')
            return render_holding_form(db, holding, investment_accounts)
        if not asset_name:
            flash('Asset name is required.', 'danger')
            return render_holding_form(db, holding, investment_accounts)
        if asset_class not in INVESTMENT_ASSET_CLASSES:
            flash('Invalid asset class selected.', 'danger')
            return render_holding_form(db, holding, investment_accounts)
        if asset_class == 'IF' and not isin:
            flash('IF holdings require an ISIN.', 'danger')
            return render_holding_form(db, holding, investment_accounts)
        if asset_class in TOTAL_VALUE_CLASSES:
            quantity = Decimal('1').quantize(DECIMAL_QUANTITY_PLACES)

        if quantity < 0 or avg_cost < 0 or current_price < 0:
            flash('Quantity and prices cannot be negative.', 'danger')
            return render_holding_form(db, holding, investment_accounts)

        db.execute(
            '''UPDATE investment_holdings
               SET account_id = ?,
                   asset_name = ?,
                   ticker = ?,
                   isin = ?,
                   asset_class = ?,
                   currency = ?,
                   quantity = ?,
                   avg_cost = ?,
                   current_price = ?,
                   linked_account_id = ?,
                   linked_category_id = ?,
                   updated_at = CURRENT_TIMESTAMP
               WHERE id = ? AND user_id = ?''',
            (
                account_id,
                asset_name,
                ticker,
                isin,
                asset_class,
                currency,
                float(quantity),
                float(avg_cost),
                float(current_price),
                *holding_link_from_form(db, current_user.id),
                holding_id,
                current_user.id,
            ),
        )
        # Its history moves with it: deleting the old (now empty) account deletes
        # that account's operations, and the totals go by the holding's account.
        db.execute(
            'UPDATE investment_operations SET account_id = ? WHERE user_id = ? AND holding_id = ?',
            (account_id, current_user.id, holding_id),
        )
        db.commit()
        flash('Holding updated successfully.', 'success')
        return redirect(url_for('investments'))

    return render_holding_form(db, holding, investment_accounts)


@app.route('/investments/holdings/<int:holding_id>/delete', methods=['POST'])
@login_required
def delete_investment_holding(holding_id):
    db = get_db()
    holding = db.execute('SELECT id FROM investment_holdings WHERE id = ? AND user_id = ?',
                         (holding_id, current_user.id)).fetchone()
    if not holding:
        flash('Holding not found.', 'danger')
        return redirect(url_for('investments'))

    db.execute('DELETE FROM investment_valuations WHERE holding_id = ? AND user_id = ?',
               (holding_id, current_user.id))
    db.execute('DELETE FROM investment_operations WHERE holding_id = ? AND user_id = ?',
               (holding_id, current_user.id))
    db.execute('DELETE FROM investment_holdings WHERE id = ? AND user_id = ?',
               (holding_id, current_user.id))
    db.commit()
    flash('Holding deleted.', 'info')
    return redirect(url_for('investments'))


@app.route('/investments/holdings/<int:holding_id>/sync-price', methods=['POST'])
@login_required
def sync_investment_holding_price(holding_id):
    db = get_db()
    base_currency = get_user_base_currency(current_user.id)

    holding = db.execute(
        '''SELECT h.*, a.user_id AS account_user_id
           FROM investment_holdings h
           JOIN accounts a ON a.id = h.account_id
           WHERE h.id = ? AND h.user_id = ? AND a.user_id = ?''',
        (holding_id, current_user.id, current_user.id),
    ).fetchone()

    if not holding:
        flash('Holding not found.', 'danger')
        return redirect(url_for('investments'))

    if holding['asset_class'] not in INVESTMENT_MARKET_SYNCABLE_CLASSES:
        flash('This asset class is not eligible for market sync.', 'warning')
        return redirect(url_for('edit_investment_holding', holding_id=holding_id))

    identifiers = resolve_holding_market_identifiers(holding)
    if not identifiers:
        flash('Cannot sync price without ticker/ISIN.', 'warning')
        return redirect(url_for('edit_investment_holding', holding_id=holding_id))

    try:
        quote = None
        last_exc = None
        for identifier in identifiers:
            try:
                quote = fetch_market_price(identifier)
                break
            except Exception as exc:
                last_exc = exc
                continue

        if quote is None:
            raise last_exc or ValueError('No provider returned a market price.')

        synced_price = convert_quote_to_holding_currency(
            db,
            quote['price'],
            quote.get('currency'),
            holding['currency'],
            base_currency,
        )
        db.execute(
            '''UPDATE investment_holdings
               SET current_price = ?, updated_at = CURRENT_TIMESTAMP
               WHERE id = ? AND user_id = ?''',
            (float(round(synced_price, 8)), holding_id, current_user.id),
        )
        db.commit()
        flash(f'Price synced from {quote["source"]}: {holding["currency"]} {synced_price:,.4f}', 'success')
    except Exception as exc:
        flash(f'Price sync failed: {exc}', 'warning')

    return redirect(url_for('edit_investment_holding', holding_id=holding_id))


@app.route('/investments/sync-prices', methods=['POST'])
@login_required
def sync_all_investment_prices():
    db = get_db()
    base_currency = get_user_base_currency(current_user.id)

    holdings = db.execute(
        '''SELECT h.*
           FROM investment_holdings h
           JOIN accounts a ON a.id = h.account_id
           WHERE h.user_id = ?
             AND a.user_id = ?
             AND a.account_type = 'investment'
             AND COALESCE(a.is_investment_dashboard, 0) = 1
           ORDER BY h.asset_name''',
        (current_user.id, current_user.id),
    ).fetchall()

    updated = 0
    skipped = []
    failed = []
    # Once, before the loop: a failed ECB fetch rolls back, which inside the loop
    # would silently undo the prices already updated for earlier holdings.
    ensure_daily_rates(db, base_currency)

    for holding in holdings:
        if holding['asset_class'] not in INVESTMENT_MARKET_SYNCABLE_CLASSES:
            skipped.append(f"{holding['asset_name']} (ineligible class)")
            continue

        identifiers = resolve_holding_market_identifiers(holding)
        if not identifiers:
            skipped.append(f"{holding['asset_name']} (missing ticker/ISIN)")
            continue

        try:
            quote = None
            last_exc = None
            for identifier in identifiers:
                try:
                    quote = fetch_market_price(identifier)
                    break
                except Exception as exc:
                    last_exc = exc
                    continue

            if quote is None:
                raise last_exc or ValueError('No provider returned a market price.')

            synced_price = convert_quote_to_holding_currency(
                db,
                quote['price'],
                quote.get('currency'),
                holding['currency'],
                base_currency,
            )
            db.execute(
                '''UPDATE investment_holdings
                   SET current_price = ?, updated_at = CURRENT_TIMESTAMP
                   WHERE id = ? AND user_id = ?''',
                (float(round(synced_price, 8)), holding['id'], current_user.id),
            )
            updated += 1
        except Exception as exc:
            failed.append(f"{holding['asset_name']}: {exc}")

    db.commit()

    if updated:
        flash(f'Updated market prices for {updated} holding(s).', 'success')
    if skipped:
        flash(f'Skipped {len(skipped)} holding(s): ' + '; '.join(skipped[:5]), 'warning')
    if failed:
        flash(f'Failed {len(failed)} holding(s): ' + '; '.join(failed[:5]), 'warning')
    if not (updated or skipped or failed):
        flash('No holdings available for market sync.', 'info')

    return redirect(url_for('investments'))


@app.route('/investments/operations/add', methods=['GET', 'POST'])
@login_required
def add_investment_operation():
    db = get_db()
    investment_accounts = get_investment_accounts(db, current_user.id)
    holdings = db.execute(
        '''SELECT h.*, a.name AS account_name
           FROM investment_holdings h
           JOIN accounts a ON a.id = h.account_id
           WHERE h.user_id = ?
             AND a.user_id = ?
             AND a.account_type = 'investment'
             AND COALESCE(a.is_investment_dashboard, 0) = 1
           ORDER BY h.asset_name''',
        (current_user.id, current_user.id),
    ).fetchall()

    if request.method == 'POST':
        account_id = request.form.get('account_id', type=int)
        holding_id = request.form.get('holding_id', type=int)
        operation_type = (request.form.get('operation_type', '') or '').strip().lower()
        note = request.form.get('note', '').strip()
        currency = normalize_currency(request.form.get('currency', 'USD'))
        operation_date = request.form.get('operation_date')
        is_reinvested = request.form.get('is_reinvested') == 'on'

        try:
            quantity = parse_decimal_field(request.form.get('quantity', 0), 'Quantity', DECIMAL_QUANTITY_PLACES)
            price_per_unit = parse_decimal_field(request.form.get('price_per_unit', 0), 'Price per unit', DECIMAL_MONEY_PLACES)
            amount = parse_decimal_field(request.form.get('amount', 0), 'Amount', DECIMAL_MONEY_PLACES)
        except ValueError:
            flash('Quantity, price and amount must be numeric.', 'danger')
            return render_template(
                'investment_operation_form.html',
                investment_accounts=investment_accounts,
                holdings=holdings,
                today=datetime.now().strftime('%Y-%m-%d'),
            )

        valid_account = any(acc['id'] == account_id for acc in investment_accounts)
        if not valid_account:
            flash('Invalid investment account selected.', 'danger')
            return render_template(
                'investment_operation_form.html',
                investment_accounts=investment_accounts,
                holdings=holdings,
                today=datetime.now().strftime('%Y-%m-%d'),
            )

        holding = None
        if holding_id:
            holding = db.execute(
                '''SELECT * FROM investment_holdings
                   WHERE id = ? AND user_id = ? AND account_id = ?''',
                (holding_id, current_user.id, account_id),
            ).fetchone()
            if not holding:
                flash('Selected holding does not belong to this account.', 'danger')
                return render_template(
                    'investment_operation_form.html',
                    investment_accounts=investment_accounts,
                    holdings=holdings,
                    today=datetime.now().strftime('%Y-%m-%d'),
                )

        if operation_type not in ('buy', 'sell', 'dividend', 'deposit', 'withdrawal'):
            flash('Invalid operation type.', 'danger')
            return render_template(
                'investment_operation_form.html',
                investment_accounts=investment_accounts,
                holdings=holdings,
                today=datetime.now().strftime('%Y-%m-%d'),
            )

        if not operation_date:
            flash('Operation date is required.', 'danger')
            return render_template(
                'investment_operation_form.html',
                investment_accounts=investment_accounts,
                holdings=holdings,
                today=datetime.now().strftime('%Y-%m-%d'),
            )

        realized_gain = None
        if operation_type in ('buy', 'sell'):
            if not holding:
                flash('Buy and sell operations require selecting a holding.', 'danger')
                return render_template(
                    'investment_operation_form.html',
                    investment_accounts=investment_accounts,
                    holdings=holdings,
                    today=datetime.now().strftime('%Y-%m-%d'),
                )
            if holding['asset_class'] in TOTAL_VALUE_CLASSES:
                flash(f"{holding['asset_class']} is held as one total value. Use Deposit / Withdrawal and "
                      'Evolution instead of buy/sell.', 'warning')
                return render_template(
                    'investment_operation_form.html',
                    investment_accounts=investment_accounts,
                    holdings=holdings,
                    today=datetime.now().strftime('%Y-%m-%d'),
                )
            if quantity <= 0 or price_per_unit <= 0:
                flash('Quantity and price per unit must be positive.', 'danger')
                return render_template(
                    'investment_operation_form.html',
                    investment_accounts=investment_accounts,
                    holdings=holdings,
                    today=datetime.now().strftime('%Y-%m-%d'),
                )

            amount = (quantity * price_per_unit).quantize(DECIMAL_MONEY_PLACES)

            old_qty = Decimal(str(holding['quantity'] or 0)).quantize(DECIMAL_QUANTITY_PLACES)
            old_avg = Decimal(str(holding['avg_cost'] or 0)).quantize(DECIMAL_MONEY_PLACES)
            # avg_cost/current_price are in the holding's currency; the trade may not be.
            to_holding_fx = Decimal(str(required_conversion_rate(db, currency, holding['currency'])))
            price_in_holding_ccy = (price_per_unit * to_holding_fx).quantize(DECIMAL_MONEY_PLACES)
            new_price = trade_price_or_current(db, holding, operation_date, price_in_holding_ccy)

            if operation_type == 'buy':
                new_qty = (old_qty + quantity).quantize(DECIMAL_QUANTITY_PLACES)
                new_avg = (((old_qty * old_avg) + (quantity * price_in_holding_ccy)) / new_qty).quantize(DECIMAL_MONEY_PLACES) if new_qty > 0 else Decimal('0')
                db.execute(
                    '''UPDATE investment_holdings
                       SET quantity = ?, avg_cost = ?, current_price = ?, updated_at = CURRENT_TIMESTAMP
                       WHERE id = ? AND user_id = ?''',
                    (float(new_qty), float(new_avg), float(new_price), holding['id'], current_user.id),
                )
            else:
                if quantity - old_qty > FRACTIONAL_TOLERANCE:
                    flash('Sell quantity cannot exceed current holding quantity.', 'danger')
                    return render_template(
                        'investment_operation_form.html',
                        investment_accounts=investment_accounts,
                        holdings=holdings,
                        today=datetime.now().strftime('%Y-%m-%d'),
                    )
                new_qty = old_qty - quantity
                if abs(new_qty) <= FRACTIONAL_TOLERANCE:
                    new_qty = Decimal('0')
                new_qty = new_qty.quantize(DECIMAL_QUANTITY_PLACES)
                # Stored in the operation's currency, like the operation amount.
                old_avg_in_trade_ccy = old_avg / to_holding_fx if to_holding_fx else old_avg
                realized_gain = ((price_per_unit - old_avg_in_trade_ccy) * quantity).quantize(DECIMAL_MONEY_PLACES)
                db.execute(
                    '''UPDATE investment_holdings
                       SET quantity = ?, current_price = ?, updated_at = CURRENT_TIMESTAMP
                       WHERE id = ? AND user_id = ?''',
                    (float(new_qty), float(new_price), holding['id'], current_user.id),
                )

        elif operation_type == 'dividend':
            if amount <= 0:
                flash('Dividend amount must be positive.', 'danger')
                return render_template(
                    'investment_operation_form.html',
                    investment_accounts=investment_accounts,
                    holdings=holdings,
                    today=datetime.now().strftime('%Y-%m-%d'),
                )

            if is_reinvested:
                if not holding:
                    flash('Reinvested dividends require a holding.', 'danger')
                    return render_template(
                        'investment_operation_form.html',
                        investment_accounts=investment_accounts,
                        holdings=holdings,
                        today=datetime.now().strftime('%Y-%m-%d'),
                    )
                if price_per_unit <= 0:
                    flash('Reinvested dividends require a positive reinvest price.', 'danger')
                    return render_template(
                        'investment_operation_form.html',
                        investment_accounts=investment_accounts,
                        holdings=holdings,
                        today=datetime.now().strftime('%Y-%m-%d'),
                    )

                if holding['asset_class'] in TOTAL_VALUE_CLASSES:
                    flash(f"{holding['asset_class']} does not use dividend reinvest share logic. "
                          'Use Deposit or Evolution instead.', 'warning')
                    return render_template(
                        'investment_operation_form.html',
                        investment_accounts=investment_accounts,
                        holdings=holdings,
                        today=datetime.now().strftime('%Y-%m-%d'),
                    )

                old_qty = Decimal(str(holding['quantity'] or 0)).quantize(DECIMAL_QUANTITY_PLACES)
                old_avg = Decimal(str(holding['avg_cost'] or 0)).quantize(DECIMAL_MONEY_PLACES)
                # Same as a buy: avg_cost/current_price are in the holding's currency, and a
                # back-dated reinvest must not replace a newer price.
                to_holding_fx = Decimal(str(required_conversion_rate(db, currency, holding['currency'])))
                price_in_holding_ccy = (price_per_unit * to_holding_fx).quantize(DECIMAL_MONEY_PLACES)
                amount_in_holding_ccy = (amount * to_holding_fx).quantize(DECIMAL_MONEY_PLACES)
                extra_qty = (amount / price_per_unit).quantize(DECIMAL_QUANTITY_PLACES)
                new_qty = (old_qty + extra_qty).quantize(DECIMAL_QUANTITY_PLACES)
                new_avg = (((old_qty * old_avg) + amount_in_holding_ccy) / new_qty).quantize(DECIMAL_MONEY_PLACES) if new_qty > 0 else Decimal('0')
                new_price = trade_price_or_current(db, holding, operation_date, price_in_holding_ccy)
                db.execute(
                    '''UPDATE investment_holdings
                       SET quantity = ?, avg_cost = ?, current_price = ?, updated_at = CURRENT_TIMESTAMP
                       WHERE id = ? AND user_id = ?''',
                    (float(new_qty), float(new_avg), float(new_price), holding['id'], current_user.id),
                )

        elif operation_type in ('deposit', 'withdrawal'):
            label = operation_type.capitalize()
            if not holding:
                flash(f'{label} operation requires selecting a holding.', 'danger')
                return render_template(
                    'investment_operation_form.html',
                    investment_accounts=investment_accounts,
                    holdings=holdings,
                    today=datetime.now().strftime('%Y-%m-%d'),
                )

            if holding['asset_class'] not in TOTAL_VALUE_CLASSES:
                flash(f'{label} operations are only for Mintos Lending and Money Market Fund holdings.', 'danger')
                return render_template(
                    'investment_operation_form.html',
                    investment_accounts=investment_accounts,
                    holdings=holdings,
                    today=datetime.now().strftime('%Y-%m-%d'),
                )

            if amount <= 0:
                flash(f'{label} amount must be positive.', 'danger')
                return render_template(
                    'investment_operation_form.html',
                    investment_accounts=investment_accounts,
                    holdings=holdings,
                    today=datetime.now().strftime('%Y-%m-%d'),
                )

            apply_total_value_flow(db, current_user.id, holding, operation_type, amount, operation_date)
            quantity = Decimal('0')
            price_per_unit = Decimal('0')

        db.execute(
            '''INSERT INTO investment_operations
               (user_id, account_id, holding_id, operation_type, quantity, price_per_unit, amount, currency,
                is_reinvested, realized_gain, note, operation_date)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (
                current_user.id,
                account_id,
                holding['id'] if holding else None,
                operation_type,
                float(quantity) if quantity > 0 else None,
                float(price_per_unit) if price_per_unit > 0 else None,
                float(amount),
                currency,
                1 if is_reinvested else 0,
                float(realized_gain) if realized_gain is not None else None,
                note,
                operation_date,
            ),
        )

        db.commit()
        flash('Investment operation saved.', 'success')
        return redirect(url_for('investments'))

    return render_template(
        'investment_operation_form.html',
        investment_accounts=investment_accounts,
        holdings=holdings,
        today=datetime.now().strftime('%Y-%m-%d'),
    )


@app.route('/investments/snapshots/add', methods=['POST'])
@login_required
def add_investment_snapshot():
    db = get_db()
    snapshot_date = request.form.get('snapshot_date', '').strip()
    currency = normalize_currency(request.form.get('currency', DEFAULT_BASE_CURRENCY))

    try:
        total_value = form_amount('total_value', 'Snapshot total value', default=0.0)
    except FormInputError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('investments'))

    if not snapshot_date:
        flash('Snapshot date is required.', 'danger')
        return redirect(url_for('investments'))
    if total_value <= 0:
        flash('Snapshot value must be greater than zero.', 'danger')
        return redirect(url_for('investments'))
    if currency not in SUPPORTED_CURRENCIES:
        flash('Unsupported snapshot currency.', 'danger')
        return redirect(url_for('investments'))

    db.execute(
        '''INSERT INTO investment_snapshots (user_id, snapshot_date, total_value, currency)
           VALUES (?, ?, ?, ?)''',
        (current_user.id, snapshot_date, total_value, currency),
    )
    db.commit()
    flash('Portfolio snapshot added.', 'success')
    return redirect(url_for('investments'))


def apply_total_value_flow(db, user_id, holding, operation_type, amount, operation_date):
    """Move money into ('deposit') or out of ('withdrawal') a total-value holding:
    what's invested changes by the amount, and so does the value unless the flow is
    dated on or before the newest valuation (then that value already includes it,
    the same rule as get_net_contributions). The caller records the operation."""
    sign = Decimal(1) if operation_type == 'deposit' else Decimal(-1)
    current = db.execute('SELECT avg_cost, current_price FROM investment_holdings WHERE id = ? AND user_id = ?',
                         (holding['id'], user_id)).fetchone()
    invested = Decimal(str(current['avg_cost'] or 0)).quantize(DECIMAL_MONEY_PLACES)
    value = Decimal(str(current['current_price'] or 0)).quantize(DECIMAL_MONEY_PLACES)
    invested = (invested + sign * amount).quantize(DECIMAL_MONEY_PLACES)
    latest = get_latest_valuation(db, user_id, holding['id'])
    if operation_date > (latest['valuation_date'] if latest else ''):
        value = (value + sign * amount).quantize(DECIMAL_MONEY_PLACES)
    db.execute(
        '''UPDATE investment_holdings
           SET quantity = 1, avg_cost = ?, current_price = ?, updated_at = CURRENT_TIMESTAMP
           WHERE id = ? AND user_id = ?''',
        (float(invested), float(value), holding['id'], user_id),
    )


def is_latest_valuation(db, user_id, holding_id, valuation_date):
    """A back-dated valuation (a back-fill, an older statement) is history: only
    the newest one may set the holding's current value."""
    return not db.execute(
        'SELECT 1 FROM investment_valuations WHERE user_id = ? AND holding_id = ? AND valuation_date > ? LIMIT 1',
        (user_id, holding_id, valuation_date),
    ).fetchone()


def apply_mintos_evolution(db, user_id, holding, valuation_date, total_value, note='', base_value=None):
    """Set a total-value holding's (Mintos, money market fund) value at a date: record a
    valuation whose return_amount is the change vs the base value (the previous
    valuation plus deposits since). Shared by the manual evolution route and the
    statement importer."""
    if base_value is None:
        base_value = get_holding_base_value(db, user_id, holding, valuation_date)
    total_value = total_value.quantize(DECIMAL_MONEY_PLACES)
    return_amount = (total_value - base_value).quantize(DECIMAL_MONEY_PLACES)
    return_pct = None
    if base_value > 0:
        return_pct = ((return_amount / base_value) * Decimal('100')).quantize(DECIMAL_MONEY_PLACES)

    db.execute(
        '''INSERT INTO investment_valuations
           (user_id, holding_id, valuation_date, total_value, currency, return_pct, return_amount, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
        (
            user_id,
            holding['id'],
            valuation_date,
            float(total_value),
            holding['currency'],
            float(return_pct) if return_pct is not None else None,
            float(return_amount),
            note,
        ),
    )
    if is_latest_valuation(db, user_id, holding['id'], valuation_date):
        db.execute(
            '''UPDATE investment_holdings
               SET quantity = 1, current_price = ?, updated_at = CURRENT_TIMESTAMP
               WHERE id = ? AND user_id = ?''',
            (float(total_value), holding['id'], user_id),
        )
    return {'total_value': total_value, 'return_amount': return_amount, 'return_pct': return_pct}


@app.route('/investments/evolution/add', methods=['POST'])
@login_required
def add_investment_evolution():
    db = get_db()
    holding_id = request.form.get('holding_id', type=int)
    valuation_date = (request.form.get('valuation_date') or '').strip()
    total_value_raw = request.form.get('total_value', '')
    return_pct_raw = request.form.get('return_pct', '')
    note = (request.form.get('note') or '').strip()

    holding = db.execute(
        '''SELECT h.*, a.id AS account_id
           FROM investment_holdings h
           JOIN accounts a ON a.id = h.account_id
           WHERE h.id = ?
             AND h.user_id = ?
             AND a.user_id = ?
             AND a.account_type = 'investment'
             AND COALESCE(a.is_investment_dashboard, 0) = 1''',
        (holding_id, current_user.id, current_user.id),
    ).fetchone()

    if not holding:
        flash('Invalid holding selected.', 'danger')
        return redirect(url_for('investments'))

    if not valuation_date:
        flash('Valuation date is required.', 'danger')
        return redirect(url_for('investments'))

    base_value = get_holding_base_value(db, current_user.id, holding, valuation_date)
    quantity = Decimal(str(holding['quantity'] or 0)).quantize(DECIMAL_QUANTITY_PLACES)

    holding_class = holding['asset_class']
    computed_total_value = None
    computed_return_amount = None
    computed_return_pct = None

    if holding_class in TOTAL_VALUE_CLASSES:
        try:
            computed_total_value = parse_decimal_field(total_value_raw, 'Total value', DECIMAL_MONEY_PLACES)
        except ValueError:
            flash('This evolution requires a valid total value.', 'danger')
            return redirect(url_for('investments'))
        if computed_total_value <= 0:
            flash('The total value must be greater than zero.', 'danger')
            return redirect(url_for('investments'))
        apply_mintos_evolution(db, current_user.id, holding, valuation_date, computed_total_value, note)
        db.commit()
        flash('Evolution recorded and returns auto-computed.', 'success')
        return redirect(url_for('investments'))

    if holding_class == 'Fixed Income Fund':
        if quantity <= 0:
            flash('Holding quantity must be greater than zero to apply fixed income yield.', 'danger')
            return redirect(url_for('investments'))
        try:
            computed_return_pct = parse_decimal_field(return_pct_raw, 'Return %', DECIMAL_MONEY_PLACES)
        except ValueError:
            flash('Fixed income evolution requires a valid return %.', 'danger')
            return redirect(url_for('investments'))

        computed_return_amount = ((base_value * computed_return_pct) / Decimal('100')).quantize(DECIMAL_MONEY_PLACES)
        computed_total_value = (base_value + computed_return_amount).quantize(DECIMAL_MONEY_PLACES)
        if computed_total_value <= 0:
            flash('Computed total value must stay positive.', 'danger')
            return redirect(url_for('investments'))

    else:
        flash('Evolution automation is available for Mintos Lending, Money Market Fund and Fixed Income Fund '
              'holdings.', 'warning')
        return redirect(url_for('investments'))

    # Total-value classes are handled earlier via apply_mintos_evolution; only the
    # per-share classes (Fixed Income Fund) reach this point.
    new_price = (computed_total_value / quantity).quantize(DECIMAL_MONEY_PLACES)
    quantity_to_store = quantity

    db.execute(
        '''INSERT INTO investment_valuations
           (user_id, holding_id, valuation_date, total_value, currency, return_pct, return_amount, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
        (
            current_user.id,
            holding['id'],
            valuation_date,
            float(computed_total_value),
            holding['currency'],
            float(computed_return_pct) if computed_return_pct is not None else None,
            float(computed_return_amount) if computed_return_amount is not None else None,
            note,
        ),
    )

    if is_latest_valuation(db, current_user.id, holding['id'], valuation_date):
        db.execute(
            '''UPDATE investment_holdings
               SET quantity = ?, current_price = ?, updated_at = CURRENT_TIMESTAMP
               WHERE id = ? AND user_id = ?''',
            (float(quantity_to_store), float(new_price), holding['id'], current_user.id),
        )

    db.commit()
    flash('Evolution recorded and returns auto-computed.', 'success')
    return redirect(url_for('investments'))


# Transaction routes
TRANSACTIONS_PER_PAGE = 100


@app.route('/transactions')
@login_required
def transactions():
    db = get_db()

    # Get filter parameters
    account_id = request.args.get('account_id', type=int)
    uncategorized = request.args.get('category_id') == 'none'
    category_id = None if uncategorized else request.args.get('category_id', type=int)
    trans_type = request.args.get('type')
    start_date = request.args.get('start_date')
    end_date = request.args.get('end_date')
    search = request.args.get('search', '').strip()

    query = '''
         SELECT t.*, a.name as account_name, a.currency as account_currency,
             c.name as category_name, c.icon as category_icon
        FROM transactions t
        JOIN accounts a ON t.account_id = a.id
        LEFT JOIN categories c ON t.category_id = c.id
        WHERE t.user_id = ?
    '''
    params = [current_user.id]

    if account_id:
        query += ' AND t.account_id = ?'
        params.append(account_id)
    if uncategorized:
        query += ' AND t.category_id IS NULL'
    elif category_id:
        query += ' AND t.category_id = ?'
        params.append(category_id)
    if trans_type:
        query += ' AND t.transaction_type = ?'
        params.append(trans_type)
    if start_date:
        query += ' AND t.date >= ?'
        params.append(start_date)
    if end_date:
        query += ' AND t.date <= ?'
        params.append(end_date)
    if search:
        query += ' AND (t.description LIKE ? OR t.payee LIKE ?)'
        params.extend([f'%{search}%', f'%{search}%'])

    total_count = db.execute(f'SELECT COUNT(*) FROM ({query})', params).fetchone()[0]
    page_count = max(1, -(-total_count // TRANSACTIONS_PER_PAGE))
    page = min(max(request.args.get('page', 1, type=int), 1), page_count)

    query += ' ORDER BY t.date DESC, t.id DESC LIMIT ? OFFSET ?'
    params.extend([TRANSACTIONS_PER_PAGE, (page - 1) * TRANSACTIONS_PER_PAGE])

    transactions = db.execute(query, params).fetchall()
    accounts = db.execute('SELECT * FROM accounts WHERE user_id = ? ORDER BY name',
                         (current_user.id,)).fetchall()
    categories = db.execute('SELECT * FROM categories WHERE user_id = ? ORDER BY name',
                           (current_user.id,)).fetchall()

    return render_template('transactions.html',
                         transactions=transactions,
                         accounts=accounts,
                         categories=categories,
                         page=page,
                         page_count=page_count,
                         total_count=total_count,
                         filters={
                             'account_id': account_id,
                             'category_id': 'none' if uncategorized else category_id,
                             'type': trans_type,
                             'start_date': start_date,
                             'end_date': end_date,
                             'search': search
                         })


def get_transfer_peer(db, user_id, transaction):
    """The other leg of a transfer between two own accounts, or None."""
    if not transaction['transfer_peer_id']:
        return None
    return db.execute(
        """SELECT t.*, a.name AS account_name, a.currency AS account_currency
           FROM transactions t JOIN accounts a ON a.id = t.account_id
           WHERE t.id = ? AND t.user_id = ? AND t.transaction_type = 'transfer'""",
        (transaction['transfer_peer_id'], user_id),
    ).fetchone()


def insert_transfer(db, user_id, from_account, to_account, amount, to_amount, fields):
    """Move `amount` out of from_account and `to_amount` (in to_account's currency)
    into to_account: two transfer legs that point at each other. to_account None =
    money leaving for an account this app doesn't track (one outgoing leg)."""
    def insert_leg(account_id, signed_amount):
        return db.execute(
            '''INSERT INTO transactions
               (user_id, account_id, category_id, transaction_type, amount, description, payee, date)
               VALUES (?, ?, ?, 'transfer', ?, ?, ?, ?)''',
            (user_id, account_id, fields['category_id'], signed_amount,
             fields['description'], fields['payee'], fields['date']),
        ).lastrowid

    out_id = insert_leg(from_account['id'], -amount)
    if to_account is None:
        return
    in_id = insert_leg(to_account['id'], to_amount)
    db.execute('UPDATE transactions SET transfer_peer_id = ? WHERE id = ?', (in_id, out_id))
    db.execute('UPDATE transactions SET transfer_peer_id = ? WHERE id = ?', (out_id, in_id))


def render_transaction_form(db, transaction=None, peer=None):
    accounts = db.execute('SELECT * FROM accounts WHERE user_id = ? ORDER BY name',
                         (current_user.id,)).fetchall()
    categories = db.execute('SELECT * FROM categories WHERE user_id = ? ORDER BY category_type, name',
                           (current_user.id,)).fetchall()
    return render_template('transaction_form.html',
                         transaction=transaction,
                         peer=peer,
                         accounts=accounts,
                         categories=categories,
                         today=datetime.now().strftime('%Y-%m-%d'))


@app.route('/transactions/add', methods=['GET', 'POST'])
@login_required
def add_transaction():
    db = get_db()

    if request.method == 'POST':
        account_id = request.form['account_id']
        category_id = request.form.get('category_id') or None
        trans_type = request.form['transaction_type']
        amount = abs(form_amount('amount', 'Amount'))
        description = request.form.get('description', '').strip()
        payee = request.form.get('payee', '').strip()
        date = request.form['date']

        if trans_type == 'transfer':
            from_account = db.execute('SELECT * FROM accounts WHERE id = ? AND user_id = ?',
                                      (account_id, current_user.id)).fetchone()
            to_account = None
            if request.form.get('to_account_id'):
                to_account = db.execute('SELECT * FROM accounts WHERE id = ? AND user_id = ?',
                                        (request.form['to_account_id'], current_user.id)).fetchone()
                if not to_account or (from_account and to_account['id'] == from_account['id']):
                    flash('Choose a different destination account.', 'danger')
                    return redirect(url_for('add_transaction'))
            if not from_account:
                flash('Account not found.', 'danger')
                return redirect(url_for('add_transaction'))
            to_amount = amount
            if to_account and normalize_currency(to_account['currency']) != normalize_currency(from_account['currency']):
                # Blank = convert at the stored exchange rate (refused when there is none).
                to_amount = abs(form_amount('to_amount', 'Amount received', default=0.0)) or round(
                    amount * required_conversion_rate(db, from_account['currency'], to_account['currency']), 2
                )
            insert_transfer(db, current_user.id, from_account, to_account, amount, to_amount, {
                'category_id': category_id, 'description': description, 'payee': payee, 'date': date,
            })
        else:
            db.execute(
                '''INSERT INTO transactions (user_id, account_id, category_id, transaction_type, amount, description, payee, date)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                (current_user.id, account_id, category_id, trans_type, amount, description, payee, date)
            )
        db.commit()
        flash('Transaction added successfully!', 'success')
        return redirect(url_for('transactions'))

    return render_transaction_form(db)


@app.route('/transactions/<int:transaction_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_transaction(transaction_id):
    db = get_db()
    transaction = db.execute('SELECT * FROM transactions WHERE id = ? AND user_id = ?',
                            (transaction_id, current_user.id)).fetchone()

    if not transaction:
        flash('Transaction not found.', 'danger')
        return redirect(url_for('transactions'))

    peer = get_transfer_peer(db, current_user.id, transaction) if transaction['transaction_type'] == 'transfer' else None

    if request.method == 'POST':
        account_id = request.form['account_id']
        category_id = request.form.get('category_id') or None
        trans_type = request.form['transaction_type']
        amount = abs(form_amount('amount', 'Amount'))
        description = request.form.get('description', '').strip()
        payee = request.form.get('payee', '').strip()
        date = request.form['date']

        stored_amount = amount
        if trans_type == 'transfer' and peer:
            # A linked leg keeps its direction; the other leg follows the edit.
            stored_amount = -amount if transaction['amount'] < 0 else amount
            account = db.execute('SELECT currency FROM accounts WHERE id = ? AND user_id = ?',
                                 (account_id, current_user.id)).fetchone()
            if account and normalize_currency(account['currency']) == normalize_currency(peer['account_currency']):
                peer_amount = -stored_amount
            else:
                # Different currencies: scale the other leg by the same factor.
                old_amount = abs(transaction['amount'])
                peer_amount = peer['amount'] * (amount / old_amount if old_amount else 1)
            db.execute(
                '''UPDATE transactions SET category_id = ?, amount = ?, description = ?, payee = ?, date = ?
                   WHERE id = ? AND user_id = ?''',
                (category_id, round(peer_amount, 2), description, payee, date, peer['id'], current_user.id)
            )
        elif trans_type == 'transfer':
            stored_amount = amount if request.form.get('transfer_direction') == 'in' else -amount
        elif peer:
            # No longer a transfer: the other leg stays as a one-sided transfer.
            db.execute('UPDATE transactions SET transfer_peer_id = NULL WHERE id IN (?, ?) AND user_id = ?',
                       (transaction_id, peer['id'], current_user.id))

        db.execute(
            '''UPDATE transactions SET account_id = ?, category_id = ?, transaction_type = ?,
               amount = ?, description = ?, payee = ?, date = ? WHERE id = ? AND user_id = ?''',
            (account_id, category_id, trans_type, stored_amount, description, payee, date, transaction_id, current_user.id)
        )
        db.commit()
        flash('Transaction updated successfully!', 'success')
        return redirect(url_for('transactions'))

    return render_transaction_form(db, transaction, peer)


@app.route('/transactions/<int:transaction_id>/category', methods=['POST'])
@login_required
def set_transaction_category(transaction_id):
    """Change only the category, from the Transactions list; the list's filters
    and page ride along in the query string so you land back where you were."""
    db = get_db()
    transaction = db.execute('SELECT * FROM transactions WHERE id = ? AND user_id = ?',
                             (transaction_id, current_user.id)).fetchone()
    category_id = request.form.get('category_id', type=int)
    if not transaction:
        flash('Transaction not found.', 'danger')
    elif category_id and not db.execute('SELECT 1 FROM categories WHERE id = ? AND user_id = ?',
                                        (category_id, current_user.id)).fetchone():
        flash('Invalid category selected.', 'danger')
    else:
        peer = get_transfer_peer(db, current_user.id, transaction)
        db.execute('UPDATE transactions SET category_id = ? WHERE id IN (?, ?) AND user_id = ?',
                   (category_id, transaction_id, peer['id'] if peer else transaction_id, current_user.id))
        db.commit()
    return redirect(url_for('transactions', **request.args))


@app.route('/transactions/category', methods=['POST'])
@login_required
def set_transactions_category():
    """Give every transaction ticked in the Transactions list one category ('none' =
    Uncategorized); like a single change, the other leg of a transfer follows."""
    db = get_db()
    transaction_ids = request.form.getlist('transaction_ids', type=int)
    category_id = request.form.get('category_id', type=int)
    if not transaction_ids:
        flash('Select at least one transaction.', 'warning')
    elif category_id and not db.execute('SELECT 1 FROM categories WHERE id = ? AND user_id = ?',
                                        (category_id, current_user.id)).fetchone():
        flash('Invalid category selected.', 'danger')
    else:
        placeholders = ','.join('?' * len(transaction_ids))
        rows = db.execute(
            f'SELECT id, transfer_peer_id FROM transactions WHERE user_id = ? AND id IN ({placeholders})',
            (current_user.id, *transaction_ids),
        ).fetchall()
        targets = {row['id'] for row in rows} | {row['transfer_peer_id'] for row in rows if row['transfer_peer_id']}
        db.executemany('UPDATE transactions SET category_id = ? WHERE id = ? AND user_id = ?',
                       [(category_id, target, current_user.id) for target in targets])
        db.commit()
        flash(f'Category changed on {len(rows)} transaction(s).', 'success')
    return redirect(url_for('transactions', **request.args))


@app.route('/transactions/<int:transaction_id>/delete', methods=['POST'])
@login_required
def delete_transaction(transaction_id):
    db = get_db()
    transaction = db.execute('SELECT * FROM transactions WHERE id = ? AND user_id = ?',
                             (transaction_id, current_user.id)).fetchone()
    if transaction:
        # Both legs of a transfer between own accounts go together.
        peer = get_transfer_peer(db, current_user.id, transaction)
        db.execute('DELETE FROM transactions WHERE id IN (?, ?) AND user_id = ?',
                   (transaction_id, peer['id'] if peer else transaction_id, current_user.id))
        db.commit()
    flash('Transaction deleted.', 'info')
    return redirect(url_for('transactions'))


# Import routes
# ---------------------------------------------------------------------------
# Bank import: raw exports dropped in data/raw/<source>/ are parsed, previewed
# and ingested as transactions (and investment operations for Trade Republic).
# ---------------------------------------------------------------------------

def parse_bank_export_date(value):
    """Return YYYY-MM-DD from a raw export timestamp, or '' when unparseable."""
    text = (value or '').strip()
    if len(text) >= 10:
        candidate = text[:10]
        try:
            datetime.strptime(candidate, '%Y-%m-%d')
            return candidate
        except ValueError:
            pass
    return ''


def revolut_refund_of(row):
    """For a Revolut refund row, the description of the purchase it reverses (its own
    description without "Refund from "; a fee refund repeats the purchase's). None
    for any other row."""
    amount = (row.get('amountWithCharges') or '').strip() or (row.get('amount') or '').strip() or '0'
    if (row.get('type') or '').strip().upper() not in REVOLUT_REFUND_TYPES or amount.startswith('-'):
        return None
    description = (row.get('description') or '').strip()
    return description[len(REVOLUT_REFUND_PREFIX):].strip() if description.startswith(REVOLUT_REFUND_PREFIX) else description


def refunded_purchase_category(db, user_id, account_id, refund_of, payee, amount, date):
    """The category of the purchase a refund reverses: an expense of the same account
    up to REFUND_PURCHASE_WINDOW_DAYS before it (or a few days after: a fee can come
    back before its withdrawal settles), of at least its amount, whose description
    is the one the refund names, or else of the same payee; the purchases of exactly
    its amount first. None unless they all carry one category."""
    purchases = db.execute(
        """SELECT category_id, description, payee, amount FROM transactions
           WHERE user_id = ? AND account_id = ? AND transaction_type = 'expense' AND category_id IS NOT NULL
             AND amount >= ? - 0.005 AND julianday(substr(?, 1, 10)) - julianday(substr(date, 1, 10)) BETWEEN ? AND ?""",
        (user_id, account_id, float(amount), date, -OWN_TRANSFER_WINDOW_DAYS, REFUND_PURCHASE_WINDOW_DAYS),
    ).fetchall()
    named = (refund_of or '').strip().lower()
    payee = (payee or '').strip().lower()
    pool = [row for row in purchases if named and (row['description'] or '').strip().lower() == named] \
        or [row for row in purchases if payee and (row['payee'] or '').strip().lower() == payee]
    pool = [row for row in pool if abs(row['amount'] - float(amount)) < 0.005] or pool
    categories = {row['category_id'] for row in pool}
    return categories.pop() if len(categories) == 1 else None


def revolut_card_row(row, leg_id):
    """A completed row of Revolut's credit card pocket as a row of the card's own
    account: a purchase, cash withdrawal or fee is an expense, a refund income
    (`refund_of` names its purchase, whose category it takes), and a repayment (the
    pocket's leg of the TRANSFER from the current account) a transfer in. `balance`
    is what the card owes after it (negative). None when the row has no date or
    amount."""
    date = (
        parse_bank_export_date(row.get('completedDate'))
        or parse_bank_export_date(row.get('startedDate'))
        or parse_bank_export_date(row.get('createdDate'))
    )
    try:
        raw_amount = (row.get('amountWithCharges') or '').strip() or (row.get('amount') or '').strip() or '0'
        amount = (Decimal(raw_amount) / Decimal('100')).quantize(Decimal('0.01'))
        balance = (Decimal((row.get('balance') or '').strip()) / 100).quantize(Decimal('0.01')) \
            if (row.get('balance') or '').strip() else None
    except InvalidOperation:
        return None
    if not date or not amount:
        return None
    repayment = (row.get('type') or '').strip().upper() == 'TRANSFER'
    description = (row.get('description') or '').strip()
    card_row = {
        'id_transaction': f'rev_{leg_id}',
        'legacy_id': None,
        'date': date,
        'datetime': (row.get('completedDate') or row.get('startedDate') or '').strip(),
        'amount': amount,
        'transaction_type': 'transfer' if repayment else 'income' if amount > 0 else 'expense',
        'currency': normalize_currency(row.get('currency')),
        'category_text': '' if repayment
        else (row.get('category') or '').strip() or (row.get('merchant_category') or '').strip(),
        'description': REVOLUT_CREDIT_REPAYMENT_TEXT if repayment else description,
        'payee': 'Revolut' if repayment else (row.get('merchant_name') or '').strip(),
        'card_repayment': repayment,
        'balance': balance,
    }
    if not repayment and revolut_refund_of(row) is not None:
        card_row['refund_of'] = revolut_refund_of(row)
    return card_row


def parse_revolut_csv(csv_text):
    """Parse a raw Revolut export (all currencies/sub-accounts) into normalized rows."""
    # Revolut exports are always comma-delimited; descriptions may contain ';',
    # so the generic delimiter sniffing helpers must not be used here.
    reader = csv.DictReader(io.StringIO(csv_text))

    skipped = defaultdict(int)
    completed_rows = []
    for row in reader:
        if not (row.get('id') or '').strip():
            continue
        state = (row.get('state') or '').strip().upper()
        if state and state != 'COMPLETED':
            skipped[state] += 1
            continue
        completed_rows.append(row)

    # Same-currency TRANSFER pairs (vault moves) share one Revolut id: both legs
    # are internal and should be typed 'transfer'.
    pair_counts = defaultdict(int)
    for row in completed_rows:
        if (row.get('type') or '').strip().upper() == 'TRANSFER':
            pair_counts[((row.get('id') or '').strip(), normalize_currency(row.get('currency')))] += 1

    # The credit card's purchases are not in the export, only its repayments: a
    # TRANSFER pair from the current account into the CREDIT pocket. The repayment
    # is booked as the card's spending and the card pocket's leg is left out, or
    # the spending would never show and the pair would just cancel out.
    credit_repayment_ids = {
        (row.get('id') or '').strip() for row in completed_rows
        if (row.get('account_type') or '').strip().upper() == 'CREDIT'
    }

    # Money-market fund pockets are SAVINGS_EXTERNAL, except older ones (the USD
    # fund) that are still typed SAVINGS: those are told apart by the fund's name on
    # their transfers. Where a currency has a SAVINGS_EXTERNAL pocket, its SAVINGS
    # one is the vault that pocket replaced (whose balance the holding's opening
    # deposit already carries), so it stays cash. A SAVINGS_EXTERNAL pocket that
    # only shows daily returns has not taken any movement over: the SAVINGS pocket
    # of its currency is still the fund's (its moves are the holding's operations).
    def pocket_type(row):
        return (row.get('account_type') or '').strip().upper()

    def fund_return(row):
        return (row.get('description') or '').strip().startswith(REVOLUT_FUND_RETURN_PREFIXES)

    external_currencies = {normalize_currency(row.get('currency')) for row in completed_rows
                           if pocket_type(row) == 'SAVINGS_EXTERNAL' and not fund_return(row)}
    savings_fund_pockets = {
        (row.get('account_id') or '').strip() for row in completed_rows
        if pocket_type(row) == 'SAVINGS' and normalize_currency(row.get('currency')) not in external_currencies
        and any(name in (row.get('description') or '') for name in REVOLUT_FUND_POCKET_NAMES)
    }

    # The pockets a sync fetches on their own (revolut_sync_pockets): the fund
    # pockets with their newest day in this file, and the credit card.
    pockets = {}
    for row in completed_rows:
        pocket_id = (row.get('account_id') or '').strip()
        if not pocket_id:
            continue
        if pocket_type(row) == 'CREDIT':
            pockets.setdefault(pocket_id, {'kind': 'credit', 'currency': normalize_currency(row.get('currency'))})
        elif pocket_type(row) == 'SAVINGS_EXTERNAL' or pocket_id in savings_fund_pockets:
            pocket = pockets.setdefault(
                pocket_id, {'kind': 'fund', 'currency': normalize_currency(row.get('currency')), 'last_date': ''})
            row_date = (parse_bank_export_date(row.get('completedDate'))
                        or parse_bank_export_date(row.get('startedDate')) or '')
            pocket['last_date'] = max(pocket['last_date'], row_date)

    rows = []
    investment_rows = []
    card_rows = []
    for row in completed_rows:
        raw_id = (row.get('id') or '').strip()
        leg_id = (row.get('legId') or '').strip() or raw_id
        if (row.get('account_type') or '').strip().upper() == 'CREDIT':
            # Left out of the cash rows; build_bank_import_plan books them in the
            # card's own account when one is mapped.
            skipped['CREDIT_CARD_POCKET'] += 1
            card_row = revolut_card_row(row, leg_id)
            if card_row:
                card_rows.append(card_row)
            continue
        if pocket_type(row).startswith('SAVINGS') and REVOLUT_FUND_INTERNAL_TEXT in (row.get('description') or '').lower():
            skipped['FUND_INTERNAL'] += 1
            continue

        date = (
            parse_bank_export_date(row.get('completedDate'))
            or parse_bank_export_date(row.get('startedDate'))
            or parse_bank_export_date(row.get('createdDate'))
        )
        if not date:
            skipped['NO_DATE'] += 1
            continue

        # Amounts are in minor units; amountWithCharges already nets out fees.
        raw_amount = (row.get('amountWithCharges') or '').strip() or (row.get('amount') or '').strip() or '0'
        try:
            amount = (Decimal(raw_amount) / Decimal('100')).quantize(Decimal('0.01'))
        except InvalidOperation:
            skipped['BAD_AMOUNT'] += 1
            continue

        row_type = (row.get('type') or '').strip().upper()
        currency = normalize_currency(row.get('currency'))
        credit_repayment = row_type == 'TRANSFER' and raw_id in credit_repayment_ids
        if credit_repayment:
            transaction_type = 'expense'
        elif row_type == 'EXCHANGE' or (row_type == 'TRANSFER' and pair_counts.get((raw_id, currency), 0) >= 2):
            transaction_type = 'transfer'
        else:
            transaction_type = 'income' if amount >= 0 else 'expense'

        if credit_repayment:
            # Without the bank's "transfers" label, which would make it a transfer again.
            rows.append({
                'id_transaction': f'rev_{leg_id}',
                'legacy_id': raw_id or None,
                'date': date,
                'amount': amount,
                'transaction_type': transaction_type,
                'currency': currency,
                'category_text': '',
                'description': REVOLUT_CREDIT_REPAYMENT_TEXT,
                'payee': 'Revolut',
                'card_repayment': True,
            })
            continue

        description = (row.get('description') or '').strip()
        comment = (row.get('comment') or '').strip()
        reason = (row.get('reason') or '').strip()
        memo_parts = [description] if description else []
        if comment and comment != description:
            memo_parts.append(comment)
        if reason:
            memo_parts.append(f'[{reason}]')

        # A money-market fund pocket's leg: with investments on, it becomes a deposit
        # or withdrawal of that fund's holding, valued at the pocket's balance (which
        # includes the returns earned since its previous movement), instead of cash.
        # A SAVINGS-typed fund pocket's balance column is no running balance (it
        # repeats a deposit's amount and is 0 after a withdrawal): no valuation.
        fund_pocket = pocket_type(row) == 'SAVINGS_EXTERNAL' or (
            pocket_type(row) == 'SAVINGS' and (row.get('account_id') or '').strip() in savings_fund_pockets)
        if fund_pocket:
            balance = None
            if pocket_type(row) == 'SAVINGS_EXTERNAL':
                try:
                    balance = (Decimal((row.get('balance') or '').strip() or '0') / 100).quantize(Decimal('0.01'))
                except InvalidOperation:
                    fund_pocket = False
            if fund_pocket and amount:
                investment_rows.append({
                    'id_transaction': f'rev_{leg_id}',
                    'date': date,
                    'datetime': (row.get('completedDate') or row.get('startedDate') or '').strip(),
                    'operation': 'RETURN' if amount > 0 and fund_return(row) else 'DEPOSIT' if amount > 0 else 'WITHDRAWAL',
                    'amount': abs(amount),
                    'balance': balance,
                    'currency': currency,
                    'name': REVOLUT_FUND_HOLDING_NAME.format(currency=currency),
                })

        rows.append({
            # legId (unique per leg) — using id would collapse exchange/vault pairs.
            'id_transaction': f'rev_{leg_id}',
            # Raw Revolut id: matches transactions imported by the old converter script.
            'legacy_id': raw_id or None,
            'date': date,
            'amount': amount,
            'transaction_type': transaction_type,
            'currency': currency,
            'category_text': (row.get('category') or '').strip() or (row.get('merchant_category') or '').strip(),
            'description': ' | '.join(memo_parts),
            'payee': (row.get('merchant_name') or '').strip(),
            'fund_pocket': fund_pocket,
        })
        if transaction_type == 'income' and revolut_refund_of(row) is not None:
            rows[-1]['refund_of'] = revolut_refund_of(row)

    return {'rows': rows, 'investment_rows': investment_rows, 'skipped': dict(skipped), 'pockets': pockets,
            'card_rows': card_rows}


def parse_trade_republic_csv(csv_text):
    """Parse a Trade Republic export into cash rows plus investment rows
    (buys, sells, fund switches, dividends, interest and Saveback rewards)."""
    reader = csv.DictReader(io.StringIO(csv_text))
    rows = []
    investment_rows = []
    skipped = defaultdict(int)

    for row in reader:
        raw_id = (row.get('id_transaction') or '').strip()
        date = parse_bank_export_date(row.get('date')) or parse_bank_export_date(row.get('datetime'))
        if not raw_id or not date:
            skipped['NO_ID_OR_DATE'] += 1
            continue

        try:
            amount = Decimal((row.get('amount') or '').strip() or '0').quantize(Decimal('0.01'))
        except InvalidOperation:
            skipped['BAD_AMOUNT'] += 1
            continue

        row_type = (row.get('type') or '').strip().upper()
        if row_type in TRADE_REPUBLIC_TRADE_TYPES:
            # Cash leg of a security trade: typed transfer so it stays out of
            # income/expense reports (the holding tracks the value instead).
            transaction_type = 'transfer'
        elif row_type in TRADE_REPUBLIC_INCOME_TYPES:
            transaction_type = 'income'
        else:
            transaction_type = 'income' if amount >= 0 else 'expense'

        id_transaction = f'tr_{raw_id}'
        symbol = normalize_isin(row.get('symbol'))
        investment_row = {
            'id_transaction': id_transaction,
            'date': date,
            'operation': row_type,
            'asset_class': (row.get('asset_class') or '').strip().upper(),
            'name': (row.get('name') or '').strip(),
            'symbol': symbol,
            'shares': (row.get('shares') or '').strip(),
            'price': (row.get('price') or '').strip(),
            'amount': abs(amount),
            'fee': (row.get('fee') or '').strip(),
            'tax': (row.get('tax') or '').strip(),
            'currency': normalize_currency(row.get('currency')),
        }
        if row_type in TRADE_REPUBLIC_SWITCH_TYPES:
            # A fund switch moves units only: no cash row.
            if investment_row['shares'] and investment_row['price']:
                investment_rows.append(investment_row)
            continue

        rows.append({
            'id_transaction': id_transaction,
            'legacy_id': None,
            'date': date,
            'amount': amount,
            'transaction_type': transaction_type,
            'currency': normalize_currency(row.get('currency')),
            'category_text': (row.get('category') or '').strip(),
            'description': (row.get('description') or '').strip(),
            'payee': (row.get('counterparty_name') or '').strip() or (row.get('name') or '').strip(),
        })

        # Income amounts are gross: book the tax TR withholds as its own expense,
        # so the cash balance matches what actually arrived.
        if row_type == 'DIVIDEND' or row_type in TRADE_REPUBLIC_RETURN_TYPES:
            withheld = tr_decimal_magnitude(row.get('tax')).quantize(Decimal('0.01'))
            if withheld > 0:
                rows.append({
                    **rows[-1],
                    'id_transaction': f'{id_transaction}_tax',
                    'amount': -withheld,
                    'transaction_type': 'expense',
                    'category_text': 'Taxes',
                    'description': f"Withholding tax: {rows[-1]['description'] or row_type}",
                })

        # Only settled trades (shares + price) move units. PRIVATE_MARKET_BUY rows
        # are cash pre-payments that are settled later by a BUY row for the same
        # ISIN — creating units from them would double-count.
        if row_type in ('BUY', 'SELL') and symbol and investment_row['shares'] and investment_row['price']:
            investment_rows.append(investment_row)
        elif row_type == 'DIVIDEND' or row_type in TRADE_REPUBLIC_RETURN_TYPES:
            investment_rows.append(investment_row)

    return {'rows': rows, 'investment_rows': investment_rows, 'skipped': dict(skipped)}


def synthetic_bank_id(prefix, *parts):
    """Stable id for exports without a transaction id: hash of the row content
    (including an occurrence index so identical rows stay distinct)."""
    base = '|'.join(str(part or '').strip() for part in parts)
    digest = hashlib.sha256(base.encode('utf-8')).hexdigest()[:16]
    return f'{prefix}_{digest}'


B100_INTERNAL_SAVE_RE = re.compile(r'off to save|move to save', re.IGNORECASE)


def parse_b100_csv(csv_text):
    """Parse a B100 export. Columns: Fecha de Operación, Fecha valor, Detalle,
    Concepto, Cantidad, Saldo tras operación, Divisa, Tipo de Movimiento."""
    reader = csv.DictReader(io.StringIO(csv_text))
    rows = []
    skipped = defaultdict(int)
    occurrences = defaultdict(int)

    for row in reader:
        try:
            date = parse_import_date((row.get('Fecha de Operación') or '').strip())
        except ValueError:
            skipped['NO_DATE'] += 1
            continue
        try:
            amount = Decimal((row.get('Cantidad') or '').strip() or '0').quantize(Decimal('0.01'))
        except InvalidOperation:
            skipped['BAD_AMOUNT'] += 1
            continue

        detalle = (row.get('Detalle') or '').strip()
        concepto = (row.get('Concepto') or '').strip()
        saldo = (row.get('Saldo tras operación') or '').strip()

        # B100's automatic-savings moves go to its savings pocket, whose side
        # isn't exported. The app account covers the whole bank (the closing
        # transfer to MyInvestor emptied current account and pocket together),
        # so the moves are left out instead of draining the balance.
        if B100_INTERNAL_SAVE_RE.search(f'{detalle} {concepto}'):
            skipped['SAVINGS_POCKET'] += 1
            continue
        transaction_type = 'income' if amount >= 0 else 'expense'

        key = (date, str(amount), detalle, concepto, saldo)
        occurrences[key] += 1

        rows.append({
            'id_transaction': synthetic_bank_id('b100', *key, occurrences[key]),
            'legacy_id': None,
            'date': date,
            'amount': amount,
            'transaction_type': transaction_type,
            'currency': normalize_currency(row.get('Divisa')),
            # Detalle text ('Transferencia enviada', ...) must NOT go into
            # category_text: is_transfer_like_category would force everything
            # to transfer and zero the account balance.
            'category_text': '',
            'description': ' | '.join(part for part in (detalle, concepto) if part),
            'payee': concepto,
        })

    return {'rows': rows, 'investment_rows': [], 'skipped': dict(skipped)}


# Monthly interest ('PERIODO 01/07/2026 31/07/2026') and the Plan Amigo
# referral bonus with its withholding ('ADM0000 ABONO/RETEN PLAN AMIGO').
MYINVESTOR_INTEREST_RE = re.compile(r'^(PERIODO\b|INTERES)', re.IGNORECASE)
MYINVESTOR_BONUS_RE = re.compile(r'PLAN AMIGO', re.IGNORECASE)
MYINVESTOR_BONUS_TAX_RE = re.compile(r'RETEN.*PLAN AMIGO', re.IGNORECASE)


def parse_myinvestor_csv(csv_text):
    """Parse a MyInvestor 'Movimientos Mi Cuenta' export. Columns (';'-delimited,
    decimal comma): Fecha de operación, Fecha de valor, Concepto, Importe, Divisa."""
    reader = csv.DictReader(io.StringIO(csv_text), delimiter=';')
    rows = []
    skipped = defaultdict(int)
    occurrences = defaultdict(int)

    for row in reader:
        fecha_valor = (row.get('Fecha de valor') or '').strip()
        try:
            date = parse_import_date((row.get('Fecha de operación') or '').strip())
        except ValueError:
            skipped['NO_DATE'] += 1
            continue
        raw_amount = (row.get('Importe') or '').strip()
        try:
            amount = Decimal(raw_amount.replace('.', '').replace(',', '.') or '0').quantize(Decimal('0.01'))
        except InvalidOperation:
            skipped['BAD_AMOUNT'] += 1
            continue

        concepto = (row.get('Concepto') or '').strip()
        if not concepto and amount == 0:
            skipped['EMPTY'] += 1
            continue

        key = (date, fecha_valor, concepto, str(amount))
        occurrences[key] += 1

        # Interest is a fixed return; the Plan Amigo bonus is promotion income
        # (not a return) with its tax withheld. Everything else moved money
        # between the user's own accounts.
        if MYINVESTOR_INTEREST_RE.search(concepto) and amount > 0:
            transaction_type, category_text = 'income', 'Intereses'
        elif MYINVESTOR_BONUS_TAX_RE.search(concepto):
            transaction_type, category_text = 'expense', 'Impuestos'
        elif MYINVESTOR_BONUS_RE.search(concepto):
            transaction_type, category_text = 'income', 'Promociones'
        else:
            transaction_type, category_text = 'transfer', ''

        rows.append({
            'id_transaction': synthetic_bank_id('myi', *key, occurrences[key]),
            'legacy_id': None,
            'date': date,
            'amount': amount,
            'transaction_type': transaction_type,
            'currency': normalize_currency(row.get('Divisa')),
            'category_text': category_text,
            'description': concepto,
            'payee': '',
        })

    return {'rows': rows, 'investment_rows': [], 'skipped': dict(skipped)}


IBAN_RE = re.compile(r'[A-Z]{2}\d{2}[A-Z0-9]{10,30}')


def open_banking_id(id_prefix, account_key, bank_id):
    """External id of an Enable Banking entry. entry_reference is only unique per
    bank account, so the id carries a short hash of the account (not the IBAN
    itself, which would then appear in every export)."""
    account_hash = hashlib.sha256((account_key or '').strip().upper().encode()).hexdigest()[:10]
    return f'{id_prefix}_{account_hash}_{bank_id}'


def parse_open_banking_csv(csv_text, id_prefix, key_by_currency=False):
    """Parse a CSV written by the Sync page from Enable Banking data
    (sync_connectors.OPEN_BANKING_CSV_FIELDS). One file may hold several bank
    accounts: 'account_key' (the IBAN) picks the app account per row; with
    key_by_currency, the IBAN plus the currency (Revolut's currency accounts share
    one IBAN, and the two legs of an exchange one entry reference)."""
    reader = csv.DictReader(io.StringIO(csv_text))
    rows = []
    skipped = defaultdict(int)
    occurrences = defaultdict(int)

    for row in reader:
        date = parse_bank_export_date(row.get('booking_date'))
        if not date:
            skipped['NO_DATE'] += 1
            continue
        try:
            amount = Decimal((row.get('amount') or '').strip() or '0').quantize(Decimal('0.01'))
        except InvalidOperation:
            skipped['BAD_AMOUNT'] += 1
            continue

        account_key = (row.get('account_key') or '').strip().upper()
        if key_by_currency:
            account_key = open_banking_currency_key(account_key, row.get('currency'))
        description = (row.get('description') or '').strip()
        payee = (row.get('payee') or '').strip()
        bank_id = (row.get('id') or '').strip()
        legacy_id = None
        # Files written before the account_iban column (None here) keyed accounts by
        # IBAN or uid; an empty value is an account without IBAN.
        account_iban = row.get('account_iban')
        has_iban = bool(account_iban.strip()) if account_iban is not None else bool(IBAN_RE.fullmatch(account_key))
        if bank_id and has_iban:
            id_transaction = open_banking_id(id_prefix, account_key, bank_id)
            # Rows imported before ids carried the account; matched only within
            # the same account, so another account's equal reference never moves it.
            legacy_id = f'{id_prefix}_{bank_id}'
        elif bank_id:
            # No IBAN (a card): its key can change when the consent is renewed, so
            # the id stays account-independent, as before.
            id_transaction = f'{id_prefix}_{bank_id}'
        else:
            # Some Redsys banks send no entry reference: hash the content.
            key = (account_key, date, str(amount), description, payee)
            occurrences[key] += 1
            id_transaction = synthetic_bank_id(id_prefix, *key, occurrences[key])

        rows.append({
            'id_transaction': id_transaction,
            'legacy_id': legacy_id,
            'legacy_same_account': bool(legacy_id),
            'date': date,
            'amount': amount,
            'transaction_type': 'income' if amount >= 0 else 'expense',
            'currency': normalize_currency(row.get('currency')),
            'mapping_key': account_key,
            'category_text': '',
            'description': description,
            'payee': payee,
        })

    return {'rows': rows, 'investment_rows': [], 'skipped': dict(skipped)}


def open_banking_currency_key(account_key, currency):
    return f'{account_key} {normalize_currency(currency)}'


def parse_revolut_bank_csv(csv_text):
    """Revolut's Enable Banking feed: the current accounts only. A transfer to or
    from the money-market fund (named after it) stays cash, typed transfer by the
    source's patterns, and also becomes a fund deposit or withdrawal, without a
    balance (the wallet cURL sync brings the fund's value)."""
    parsed = parse_open_banking_csv(csv_text, 'rvb', key_by_currency=True)
    for row in parsed['rows']:
        text = f"{row['description']} {row['payee']}"
        if row['amount'] and any(name in text for name in REVOLUT_FUND_POCKET_NAMES):
            parsed['investment_rows'].append({
                'id_transaction': f"{row['id_transaction']}_fund",
                'date': row['date'],
                'datetime': row['date'],
                # Money leaving the current account goes into the fund.
                'operation': 'DEPOSIT' if row['amount'] < 0 else 'WITHDRAWAL',
                'amount': abs(row['amount']),
                'balance': None,
                'currency': row['currency'],
                'name': REVOLUT_FUND_HOLDING_NAME.format(currency=row['currency']),
            })
    return parsed


def load_xlsx_worksheet(path):
    try:
        openpyxl = importlib.import_module('openpyxl')
    except ImportError as exc:
        raise ValueError('openpyxl is required for XLSX bank imports') from exc
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        # Not read_only: some statements report broken sheet dimensions there.
        workbook = openpyxl.load_workbook(path, data_only=True)
    return workbook[workbook.sheetnames[0]]


def _edenred_format_a_ranges(folder, product_token):
    """(first date, last date) of each Format-A ('Movimientos') file for this product.
    Format-B rows within one are skipped (Format A has them, with merchant text);
    the others fill in what A doesn't reach, before and after it."""
    ranges = []
    if not os.path.isdir(folder):
        return ranges
    for name in sorted(os.listdir(folder)):
        if not name.lower().endswith('.xlsx'):
            continue
        path = os.path.join(folder, name)
        if _edenred_file_product(path) != product_token:
            continue
        try:
            worksheet = load_xlsx_worksheet(path)
        except Exception:
            continue
        rows = list(worksheet.iter_rows(values_only=True))
        if _edenred_is_format_b(rows):
            continue  # Format-B file, not Format A
        dates = list(_edenred_format_a_dates(rows))
        if dates:
            ranges.append((min(dates), max(dates)))
    return ranges


def _edenred_format_a_dates(rows):
    in_table = False
    for raw_row in rows:
        cells = list(raw_row) + [None] * 3
        if not in_table:
            if str(cells[0] or '').strip() == 'Fecha':
                in_table = True
            continue
        raw_date = cells[0]
        if raw_date is None:
            continue
        timestamp = raw_date.strftime('%Y-%m-%d %H:%M:%S') if isinstance(raw_date, datetime) else str(raw_date).strip()
        date = parse_bank_export_date(timestamp)
        if date:
            yield date


def _edenred_file_product(path):
    """Which Edenred product a file belongs to, decided by its filename
    ('...Movilidad...' -> movilidad, '...Restaurante...' -> restaurant). The
    filename is authoritative for routing each export to the right account."""
    name = os.path.basename(path).lower()
    if 'movilidad' in name:
        return 'movilidad'
    if 'restaurante' in name:
        return 'restaurant'
    return None


def _edenred_is_format_b(rows):
    """True for the plain 'Sheet1' export (signed amounts, no merchant text) vs
    the 'Movimientos' export (Format A). Layout family only, product-agnostic."""
    if not rows:
        return False
    header = [str(c or '') for c in (list(rows[0]) + [None] * 5)[:5]]
    return 'Num. Tarjeta' in header[0] or 'Tipo de Operaci' in header[0]


def parse_edenred_xlsx(path, product_token):
    """Parse an Edenred movements export. Files are routed to a product by their
    filename; two layouts exist: Format A ('Movimientos' sheet, rich merchant
    text) and Format B ('Sheet1', signed amounts, no merchant, longer history)."""
    if _edenred_file_product(path) != product_token:
        return {'rows': [], 'investment_rows': [], 'skipped': {}}
    worksheet = load_xlsx_worksheet(path)
    rows = list(worksheet.iter_rows(values_only=True))
    if _edenred_is_format_b(rows):
        return _parse_edenred_format_b(path, rows, product_token)
    return _parse_edenred_format_a(rows, product_token)


def _parse_edenred_format_a(rows, product_token):
    """Format A ('Movimientos'): the table starts at a 'Fecha' header row; rows
    carry rich merchant text. The file was already routed by filename."""
    out = []
    skipped = defaultdict(int)
    occurrences = defaultdict(int)

    in_table = False
    for raw_row in rows:
        cells = list(raw_row) + [None] * 3
        first = str(cells[0] or '').strip()
        if not in_table:
            if first == 'Fecha':
                in_table = True
            continue

        raw_date, detail, importe = cells[0], cells[1], cells[2]
        if raw_date is None:
            continue
        timestamp = raw_date.strftime('%Y-%m-%d %H:%M:%S') if isinstance(raw_date, datetime) else str(raw_date).strip()
        date = parse_bank_export_date(timestamp)
        if not date:
            skipped['NO_DATE'] += 1
            continue
        try:
            amount = Decimal(str(importe if importe is not None else '0')).quantize(Decimal('0.01'))
        except InvalidOperation:
            skipped['BAD_AMOUNT'] += 1
            continue

        detail = str(detail or '').strip()
        # Edenred amounts are charges: RECARGA rows are top-ups, the rest is
        # spending (positive) or a refund (negative charge -> money back in).
        is_topup = detail.strip().upper() == 'RECARGA'
        if not is_topup:
            amount = -amount
        transaction_type = 'income' if amount >= 0 else 'expense'

        key = (product_token, timestamp, detail, str(abs(amount)))
        occurrences[key] += 1

        out.append({
            'id_transaction': synthetic_bank_id('edr', *key, occurrences[key]),
            'legacy_id': None,
            'date': date,
            'amount': amount,
            'transaction_type': transaction_type,
            'currency': 'EUR',
            'category_text': '',
            'description': detail,
            'payee': '' if is_topup else detail.split(' - ')[0].strip(),
        })

    return {'rows': out, 'investment_rows': [], 'skipped': dict(skipped)}


# Format B's date column, by product: the first one the export has. Each product
# keeps the one its earlier exports had (mobility: execution date; restaurant:
# operation date), since a row's id is built from it.
EDENRED_FORMAT_B_DATE_COLUMNS = {
    'movilidad': ('fecha ejecucion', 'fecha operacion', 'fecha'),
    'restaurant': ('fecha operacion', 'fecha ejecucion', 'fecha'),
}


def _edenred_format_b_columns(header, product_token):
    """(type, date, amount) column indexes of a Format-B header, found by name: the
    export has gained columns over time ('Num. Tarjeta', 'Usuario', 'Afiliado',
    'Fecha Operación' next to 'Fecha Ejecución'). ValueError for a layout without them."""
    names = []
    for cell in header:
        text = unicodedata.normalize('NFKD', str(cell or ''))
        names.append(''.join(ch for ch in text if not unicodedata.combining(ch)).strip().lower())

    def column(*candidates):
        return next((names.index(name) for name in candidates if name in names), None)

    indexes = (column('tipo de operacion'), column(*EDENRED_FORMAT_B_DATE_COLUMNS[product_token]), column('monto'))
    if None in indexes:
        raise ValueError(f"unknown Edenred export columns: {', '.join(str(cell) for cell in header if cell)}")
    return indexes


def _parse_edenred_format_b(path, rows, product_token):
    """Format B ('Sheet1'): signed amounts, no merchant text, a longer history. Rows
    within the dates of a Format-A file are skipped so the richer A row wins; the
    rest fill in before and after it."""
    type_idx, date_idx, amount_idx = _edenred_format_b_columns(rows[0], product_token)
    covered = _edenred_format_a_ranges(os.path.dirname(path), product_token)

    out = []
    skipped = defaultdict(int)
    occurrences = defaultdict(int)
    for raw_row in rows[1:]:
        cells = list(raw_row) + [None] * len(rows[0])
        raw_date, monto = cells[date_idx], cells[amount_idx]
        if raw_date is None or monto is None:
            continue
        timestamp = raw_date.strftime('%Y-%m-%d %H:%M:%S') if isinstance(raw_date, datetime) else str(raw_date).strip()
        date = parse_bank_export_date(timestamp)
        if not date:
            skipped['NO_DATE'] += 1
            continue
        if any(first <= date <= last for first, last in covered):
            skipped['COVERED_BY_FORMAT_A'] += 1
            continue
        try:
            amount = Decimal(str(monto)).quantize(Decimal('0.01'))
        except InvalidOperation:
            skipped['BAD_AMOUNT'] += 1
            continue

        op_type = str(cells[type_idx] or '').strip()
        transaction_type = 'income' if amount >= 0 else 'expense'

        key = (product_token, date, str(abs(amount)))
        occurrences[key] += 1

        out.append({
            'id_transaction': synthetic_bank_id('edr', *key, occurrences[key]),
            'legacy_id': None,
            'date': date,
            'amount': amount,
            'transaction_type': transaction_type,
            'currency': 'EUR',
            'category_text': '',
            'description': op_type,
            'payee': '',
        })

    return {'rows': out, 'investment_rows': [], 'skipped': dict(skipped)}


def parse_iberia_cards_xlsx(path):
    """Parse an Iberia Cards monthly statement: transaction tables follow a
    'N° / FECHA OPERACIÓN / COMERCIO / IMPORTE DIVISA / IMPORTE EUROS' header
    (one table per card)."""
    worksheet = load_xlsx_worksheet(path)
    rows = []
    skipped = defaultdict(int)
    occurrences = defaultdict(int)

    in_table = False
    for raw_row in worksheet.iter_rows(values_only=True):
        cells = list(raw_row) + [None] * 9
        fecha, comercio, importe_eur = cells[2], cells[3], cells[5]

        if isinstance(fecha, str) and 'FECHA OPERACI' in fecha.upper():
            in_table = True
            continue
        if not in_table:
            continue

        if isinstance(fecha, datetime):
            date = fecha.strftime('%Y-%m-%d')
        else:
            try:
                date = parse_import_date(str(fecha or '').strip())
            except ValueError:
                # Dateless row with COMERCIO text = summary block ('Deuda
                # pendiente...', 'TOTAL A CARGAR') ends the table; blank spacer
                # rows are tolerated.
                if str(comercio or '').strip():
                    in_table = False
                continue

        if not isinstance(importe_eur, (int, float)):
            skipped['BAD_AMOUNT'] += 1
            continue
        comercio = str(comercio or '').strip()
        # Statement amounts are charges: positive = expense, negative = refund.
        amount = (-Decimal(str(importe_eur))).quantize(Decimal('0.01'))
        transaction_type = 'income' if amount >= 0 else 'expense'

        key = (date, comercio, str(abs(amount)))
        occurrences[key] += 1

        rows.append({
            'id_transaction': synthetic_bank_id('ibc', *key, occurrences[key]),
            'legacy_id': None,
            'date': date,
            'amount': amount,
            'transaction_type': transaction_type,
            'currency': 'EUR',
            'category_text': '',
            'description': comercio,
            'payee': comercio,
        })

    return {'rows': rows, 'investment_rows': [], 'skipped': dict(skipped)}


def parse_mintos_xlsx(path):
    """Aggregate a Mintos 'Investors Account Statement' export. Deposits and
    withdrawals are the money moved in and out (cost basis); earnings/costs net into
    the gain; internal moves (cash<->loans) only shift allocation. Interest comes in
    fractions of a cent, so amounts are summed as exported and rounded once.
    Assumes a full-history export."""
    worksheet = load_xlsx_worksheet(path)
    rows = list(worksheet.iter_rows(values_only=True))
    skipped = defaultdict(int)
    result = {
        'currency': 'EUR',
        'statement_end_date': '',
        'date_from': '',
        'flows': [],
        'total_deposits': Decimal('0'),
        'total_withdrawals': Decimal('0'),
        'net_earnings': Decimal('0'),
        'cash_balance': Decimal('0'),
        'outstanding_principal': Decimal('0'),
        'current_total_value': Decimal('0'),
        'bucket_counts': {'external_deposit': 0, 'external_withdrawal': 0, 'internal': 0, 'earning': 0, 'cost': 0},
        'skipped': {},
    }
    if not rows:
        return result

    header = [str(c or '').strip() for c in rows[0]]

    def col(name):
        return header.index(name) if name in header else None

    idx_date = col('Date')
    idx_type = col('Transaction Type')
    idx_amount = col('Amount')
    idx_currency = col('Currency')
    if idx_date is None or idx_type is None or idx_amount is None:
        skipped['BAD_HEADER'] += 1
        result['skipped'] = dict(skipped)
        return result

    occurrences = defaultdict(int)
    currencies = set()
    min_date = max_date = ''
    internal_sum = Decimal('0')
    for raw_row in rows[1:]:
        cells = list(raw_row) + [None] * (len(header) + 1)
        raw_date, raw_type, raw_amount = cells[idx_date], cells[idx_type], cells[idx_amount]
        if raw_type is None and raw_amount is None:
            continue
        timestamp = raw_date.strftime('%Y-%m-%d %H:%M:%S') if isinstance(raw_date, datetime) else str(raw_date or '').strip()
        date = parse_bank_export_date(timestamp)
        if not date:
            skipped['NO_DATE'] += 1
            continue
        try:
            amount = Decimal(str(raw_amount if raw_amount is not None else '0'))
        except InvalidOperation:
            skipped['BAD_AMOUNT'] += 1
            continue

        op_type = str(raw_type or '').strip()
        op_key = op_type.lower()
        if idx_currency is not None and cells[idx_currency]:
            currencies.add(str(cells[idx_currency]).strip().upper())
        if date > max_date:
            max_date = date
        if not min_date or date < min_date:
            min_date = date

        if op_key in MINTOS_DEPOSIT_TYPES or op_key in MINTOS_WITHDRAWAL_TYPES:
            operation_type = 'deposit' if op_key in MINTOS_DEPOSIT_TYPES else 'withdrawal'
            amount = amount.quantize(Decimal('0.01'))  # whole cents; the id is built from it
            result['bucket_counts'][f'external_{operation_type}'] += 1
            occ_key = (date, op_key, str(amount))
            occurrences[occ_key] += 1
            result['flows'].append({
                'id_transaction': synthetic_bank_id('mintos', date, op_key, str(amount), occurrences[occ_key]),
                'date': date,
                'operation_type': operation_type,
                'amount': abs(amount),
                'type': op_type,
            })
            result[f'total_{operation_type}s'] += abs(amount)
        elif op_key in MINTOS_INTERNAL_TYPES:
            result['bucket_counts']['internal'] += 1
            internal_sum += amount
        elif op_key in MINTOS_EARNING_TYPES:
            result['bucket_counts']['earning'] += 1
            result['net_earnings'] += amount
        elif op_key in MINTOS_COST_TYPES:
            result['bucket_counts']['cost'] += 1
            result['net_earnings'] += amount  # costs are already negative
        else:
            skipped[f'UNKNOWN_TYPE:{op_type}'] += 1
            continue

        result['cash_balance'] += amount

    # The statement's own span: newer exports have no 'Date from' column, and in
    # older ones it was the requested window, not the first movement.
    result['date_from'] = min_date
    result['statement_end_date'] = max_date
    result['net_earnings'] = result['net_earnings'].quantize(Decimal('0.01'))
    result['cash_balance'] = result['cash_balance'].quantize(Decimal('0.01'))
    result['outstanding_principal'] = (-internal_sum).quantize(Decimal('0.01'))
    result['current_total_value'] = (
        result['total_deposits'] - result['total_withdrawals'] + result['net_earnings']
    ).quantize(Decimal('0.01'))
    if len(currencies) == 1:
        result['currency'] = currencies.pop()
    elif len(currencies) > 1:
        skipped['MIXED_CURRENCY'] += 1
    result['skipped'] = dict(skipped)
    return result


def find_or_create_mintos_holding(db, user_id, account_id, create_if_missing, currency='EUR'):
    """Return the Mintos Lending holding in an investment account (creating it
    when asked). When several exist the caller must pass an explicit holding_id."""
    holding = db.execute(
        '''SELECT * FROM investment_holdings
           WHERE user_id = ? AND account_id = ? AND asset_class = 'Mintos Lending'
           ORDER BY id''',
        (user_id, account_id),
    ).fetchone()
    if holding or not create_if_missing:
        return holding
    cursor = db.execute(
        '''INSERT INTO investment_holdings
           (user_id, account_id, asset_name, ticker, isin, asset_class, currency,
            quantity, avg_cost, current_price, updated_at)
           VALUES (?, ?, 'Mintos', '', '', 'Mintos Lending', ?, 1, 0, 0, CURRENT_TIMESTAMP)''',
        (user_id, account_id, currency),
    )
    return db.execute(
        'SELECT * FROM investment_holdings WHERE id = ?', (cursor.lastrowid,)
    ).fetchone()


def list_mintos_files():
    if not os.path.isdir(MINTOS_FOLDER):
        return []
    return sorted(
        name for name in os.listdir(MINTOS_FOLDER)
        if name.lower().endswith(MINTOS_EXTENSIONS) and os.path.isfile(os.path.join(MINTOS_FOLDER, name))
    )


def build_mintos_import_plan(db, user_id, account_id, holding_id, create_holding):
    """Parse and merge every Mintos export, resolve the target holding, and work
    out the deposits and withdrawals to add and the total value to book. Shared by
    preview and confirm. Assumes each file is a full-history export (from the
    account's first movement)."""
    files = list_mintos_files()
    merged_flows = {}
    skipped = defaultdict(int)
    file_summaries = []
    latest = None
    earliest_from = None

    for name in files:
        path = os.path.join(MINTOS_FOLDER, name)
        try:
            parsed = parse_mintos_xlsx(path)
        except Exception as exc:
            raise ValueError(f'Could not read {name}: {exc}')
        for flow in parsed['flows']:
            merged_flows[flow['id_transaction']] = flow
        for state, count in parsed['skipped'].items():
            skipped[state] += count
        file_summaries.append({
            'name': name,
            'row_count': sum(parsed['bucket_counts'].values()),
            'flows': len(parsed['flows']),
        })
        # The statement reaching the latest date is authoritative (file names are
        # DD_MM_YYYY, so name order is not date order).
        if latest is None or parsed['statement_end_date'] >= latest['statement_end_date']:
            latest = parsed
        if parsed['date_from'] and (earliest_from is None or parsed['date_from'] < earliest_from):
            earliest_from = parsed['date_from']

    # Resolve the existing holding (without creating) for preview math.
    holding = None
    if holding_id:
        holding = db.execute(
            '''SELECT * FROM investment_holdings
               WHERE id = ? AND user_id = ? AND account_id = ? AND asset_class = 'Mintos Lending' ''',
            (holding_id, user_id, account_id),
        ).fetchone()
    elif account_id:
        holding = find_or_create_mintos_holding(db, user_id, account_id, create_if_missing=False)

    existing_op_ids = {
        row['id_transaction'] for row in db.execute(
            'SELECT id_transaction FROM investment_operations WHERE user_id = ? AND id_transaction IS NOT NULL',
            (user_id,),
        ).fetchall()
    }
    flows = sorted(merged_flows.values(), key=lambda f: (f['date'], f['id_transaction']))
    new_flows = [f for f in flows if f['id_transaction'] not in existing_op_ids]
    new_flow_total = sum(
        (f['amount'] if f['operation_type'] == 'deposit' else -f['amount'] for f in new_flows), Decimal('0')
    ).quantize(DECIMAL_MONEY_PLACES)
    movements = []
    for operation_type, label in (('deposit', 'Deposits'), ('withdrawal', 'Withdrawals')):
        of_type = [f for f in flows if f['operation_type'] == operation_type]
        new = [f for f in of_type if f['id_transaction'] not in existing_op_ids]
        movements.append({
            'label': label,
            'total': latest[f'total_{operation_type}s'] if latest else Decimal('0'),
            'new_count': len(new),
            'new_total': sum((f['amount'] for f in new), Decimal('0')),
            'existing_count': len(of_type) - len(new),
        })

    current_total_value = latest['current_total_value'] if latest else Decimal('0')
    statement_end_date = latest['statement_end_date'] if latest else ''
    net_earnings = latest['net_earnings'] if latest else Decimal('0')

    base_value = get_holding_base_value(db, user_id, holding, statement_end_date) if holding else Decimal('0')
    projected_base = (base_value + new_flow_total).quantize(DECIMAL_MONEY_PLACES)
    gain_to_book = (current_total_value - projected_base).quantize(DECIMAL_MONEY_PLACES) if current_total_value else Decimal('0')

    # A windowed (non-full-history) export would understate deposits/earnings.
    partial_warning = bool(latest and earliest_from and latest['date_from'] and latest['date_from'] > earliest_from)

    return {
        'files': file_summaries,
        'currency': latest['currency'] if latest else DEFAULT_BASE_CURRENCY,
        'statement_end_date': statement_end_date,
        'date_from': latest['date_from'] if latest else '',
        'flows': flows,
        'movements': movements,
        'net_earnings': net_earnings,
        'current_total_value': current_total_value,
        'gain_to_book': gain_to_book,
        'bucket_counts': latest['bucket_counts'] if latest else {},
        'skipped': dict(skipped),
        'holding': holding,
        'partial_warning': partial_warning,
    }


def import_mintos_statement(db, user_id, holding, plan):
    """Book new deposits and withdrawals (apply_total_value_flow), then set the
    current total value via an evolution valuation. Idempotent: flows are keyed by
    id_transaction and a statement already booked at the same date and value is
    left unchanged."""
    existing_ids = {
        row['id_transaction'] for row in db.execute(
            'SELECT id_transaction FROM investment_operations WHERE user_id = ? AND id_transaction IS NOT NULL',
            (user_id,),
        ).fetchall()
    }
    created = {'deposit': 0, 'withdrawal': 0}
    for flow in plan['flows']:
        if flow['id_transaction'] in existing_ids:
            continue
        apply_total_value_flow(db, user_id, holding, flow['operation_type'], flow['amount'], flow['date'])
        db.execute(
            '''INSERT INTO investment_operations
               (user_id, account_id, holding_id, operation_type, amount, currency, is_reinvested, note, operation_date, id_transaction)
               VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)''',
            (
                user_id,
                holding['account_id'],
                holding['id'],
                flow['operation_type'],
                float(flow['amount']),
                holding['currency'],
                'Imported from Mintos statement',
                flow['date'],
                flow['id_transaction'],
            ),
        )
        created[flow['operation_type']] += 1

    holding = db.execute('SELECT * FROM investment_holdings WHERE id = ?', (holding['id'],)).fetchone()

    valuation_action = 'none'
    target_value = plan['current_total_value']
    valuation_date = plan['statement_end_date']
    if target_value and valuation_date:
        existing_val = db.execute(
            'SELECT id, total_value FROM investment_valuations WHERE user_id = ? AND holding_id = ? AND valuation_date = ?',
            (user_id, holding['id'], valuation_date),
        ).fetchone()
        if existing_val is not None and Decimal(str(existing_val['total_value'])).quantize(DECIMAL_MONEY_PLACES) == target_value.quantize(DECIMAL_MONEY_PLACES):
            valuation_action = 'unchanged'
        else:
            if existing_val is not None:
                db.execute('DELETE FROM investment_valuations WHERE id = ?', (existing_val['id'],))
                valuation_action = 'updated'
            else:
                valuation_action = 'created'
            # Base = previous valuation + deposits since (including the ones just
            # added), computed after dropping a superseded same-date valuation.
            apply_mintos_evolution(
                db, user_id, holding, valuation_date, target_value,
                note='Imported from Mintos statement',
            )

    return {
        'deposits_created': created['deposit'],
        'withdrawals_created': created['withdrawal'],
        'valuation_action': valuation_action,
    }


BANK_IMPORT_PARSERS = {
    'revolut': parse_revolut_csv,
    'trade_republic': parse_trade_republic_csv,
    'b100': parse_b100_csv,
    'edenred_restaurant': lambda path: parse_edenred_xlsx(path, 'restaurant'),
    'edenred_mobility': lambda path: parse_edenred_xlsx(path, 'movilidad'),
    'iberia_cards': parse_iberia_cards_xlsx,
    'myinvestor': parse_myinvestor_csv,
    'bankinter': lambda csv_text: parse_open_banking_csv(csv_text, 'bki'),
    'ing': lambda csv_text: parse_open_banking_csv(csv_text, 'ing'),
    'revolut_bank': parse_revolut_bank_csv,
}


def list_bank_import_files(source):
    config = BANK_IMPORT_SOURCES[source]
    folder = config['folder']
    if not os.path.isdir(folder):
        return []
    return sorted(
        name for name in os.listdir(folder)
        if name.lower().endswith(config['extensions']) and os.path.isfile(os.path.join(folder, name))
    )


def parse_bank_file(source, path):
    """Parse one statement file of a source: xlsx parsers take the path, CSV ones the text."""
    parser = BANK_IMPORT_PARSERS[source]
    if path.lower().endswith('.xlsx'):
        return parser(path)
    with open(path, encoding='utf-8-sig', newline='') as handle:
        return parser(handle.read())


def bank_folder_file_check(folder):
    """Upload check for a bank folder: every source reading that folder must parse
    the file (Edenred's two cards share one, and each parser skips the other's files)."""
    sources = [key for key, config in BANK_IMPORT_SOURCES.items() if config['folder'] == folder]
    return lambda path: [parse_bank_file(key, path) for key in sources]


def store_checked_upload(upload, folder, filename, check):
    """Save an uploaded statement into `folder` only once `check(path)` reads it:
    a broken file left there would make every later import of that source fail.
    Like before, a same-name upload replaces the earlier file, which is how a
    corrected re-export fixes a broken one. Returns the stored name; raises
    ValueError when the file can't be read."""
    os.makedirs(folder, exist_ok=True)
    # A subfolder (skipped by the file listings) keeps the real name, which
    # parsers like Edenred's read the card product from.
    staging = os.path.join(folder, f'.incoming-{secrets.token_hex(4)}')
    os.makedirs(staging)
    staged = os.path.join(staging, filename)
    try:
        upload.save(staged)
        try:
            check(staged)
        except Exception as exc:
            raise ValueError(f'Could not read {filename}: {exc}. The file was not added.') from None
        os.replace(staged, os.path.join(folder, filename))
        return filename
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def load_bank_source_rows(source):
    """Parse and merge every file found for a source; newest file wins per id."""
    config = BANK_IMPORT_SOURCES[source]

    merged_rows = {}
    merged_investments = {}
    merged_cards = {}
    skipped = defaultdict(int)
    file_summaries = []
    duplicate_count = 0

    # Sorted ascending: filenames carry the export date, so later files override
    # overlapping ids from earlier exports.
    for name in list_bank_import_files(source):
        try:
            parsed = parse_bank_file(source, os.path.join(config['folder'], name))
        except Exception as exc:
            raise ValueError(f'Could not read {name}: {exc}')

        for state, count in parsed['skipped'].items():
            skipped[state] += count
        for row in parsed['rows']:
            if row['id_transaction'] in merged_rows:
                duplicate_count += 1
            merged_rows[row['id_transaction']] = row
        for inv_row in parsed['investment_rows']:
            merged_investments[inv_row['id_transaction']] = inv_row
        for card_row in parsed.get('card_rows', []):
            merged_cards[card_row['id_transaction']] = card_row

        file_summaries.append({'name': name, 'row_count': len(parsed['rows'])})

    return {
        'files': file_summaries,
        'rows': sorted(merged_rows.values(), key=lambda row: (row['date'], row['id_transaction'])),
        'investment_rows': sorted(merged_investments.values(), key=lambda row: (row['date'], row['id_transaction'])),
        'card_rows': sorted(merged_cards.values(), key=lambda row: (row['date'], row['datetime'], row['id_transaction'])),
        'skipped': dict(skipped),
        'cross_file_duplicates': duplicate_count,
    }


REVOLUT_WALLET_ID_FILTER = "id_transaction LIKE 'rev\\_%' ESCAPE '\\'"


def revolut_wallet_last_date(db, user_id, account_ids):
    """Newest row the wallet cURL sync booked in these accounts (None if none)."""
    ids = [int(account_id) for account_id in account_ids if str(account_id or '').strip()]
    if not ids:
        return None
    return db.execute(
        f'''SELECT MAX(date) FROM transactions
            WHERE user_id = ? AND account_id IN ({','.join('?' for _ in ids)}) AND {REVOLUT_WALLET_ID_FILTER}''',
        (user_id, *ids),
    ).fetchone()[0]


def revolut_bank_feed_from(db, user_id):
    """Cut-over date from which the Revolut bank feed (not the wallet cURL) books
    Revolut's cash; None until the feed is connected and has imported once."""
    if not get_user_setting(db, user_id, 'enable_banking.revolut_bank', None):
        return None
    settings = get_user_setting(db, user_id, 'bank_import.revolut_bank', None) or {}
    return (settings.get('from_date') or '').strip() or None


def drop_rows_booked_by_wallet_sync(db, user_id, rows, day):
    """Bank-feed rows of the cut-over day minus those the wallet sync already
    booked there: one for one, matched by account and signed amount."""
    signed = "CASE transaction_type WHEN 'income' THEN amount WHEN 'expense' THEN -amount ELSE amount END"
    booked = defaultdict(int)
    for row in db.execute(
        f'SELECT account_id, {signed} AS amount FROM transactions WHERE user_id = ? AND date = ? AND {REVOLUT_WALLET_ID_FILTER}',
        (user_id, day),
    ).fetchall():
        booked[(row['account_id'], Decimal(str(row['amount'])).quantize(DECIMAL_MONEY_PLACES))] += 1
    kept = []
    for row in rows:
        key = (row['account_id'], Decimal(str(row['amount'])).quantize(DECIMAL_MONEY_PLACES))
        if row['date'] == day and booked[key] > 0:
            booked[key] -= 1
            continue
        kept.append(row)
    return kept


def categorize_bank_feed_from_wallet(db, user_id, wallet_rows):
    """The Revolut bank feed carries no category. Give its uncategorized income and
    expenses the category the wallet export implies for the same movement: same
    currency and signed amount within OWN_TRANSFER_WINDOW_DAYS, one for one, a shared
    name word first, then the nearest day. Only a category of the row's own type is
    set, except for a refund (the wallet row's `refund_of`): income that takes the
    category of the purchase it reverses, or else the wallet's. Returns how many
    rows got one."""
    signed = "CASE t.transaction_type WHEN 'income' THEN t.amount ELSE -t.amount END"
    bank_rows = db.execute(
        f'''SELECT t.id, t.date, {signed} AS amount, t.transaction_type, t.description, t.payee, a.currency,
                   t.account_id
            FROM transactions t JOIN accounts a ON a.id = t.account_id
            WHERE t.user_id = ? AND t.category_id IS NULL AND t.transaction_type IN ('income', 'expense')
              AND t.id_transaction LIKE 'rvb\\_%' ESCAPE '\\' ''',
        (user_id,),
    ).fetchall()
    if not bank_rows:
        return 0
    wallet_by_amount = defaultdict(list)
    for index, row in enumerate(wallet_rows):
        wallet_by_amount[(row['currency'], Decimal(str(row['amount'])).quantize(DECIMAL_MONEY_PLACES))].append(index)

    pairs = []
    for bank in bank_rows:
        key = (normalize_currency(bank['currency']), Decimal(str(bank['amount'])).quantize(DECIMAL_MONEY_PLACES))
        bank_day = datetime.strptime(bank['date'][:10], '%Y-%m-%d')
        for index in wallet_by_amount.get(key, ()):
            wallet = wallet_rows[index]
            days = abs((datetime.strptime(wallet['date'][:10], '%Y-%m-%d') - bank_day).days)
            if days <= OWN_TRANSFER_WINDOW_DAYS:
                shares_word = bool(transfer_name_words(bank) & transfer_name_words(wallet))
                pairs.append((not shares_word, days, bank['id'], index))

    categories = db.execute('SELECT * FROM categories WHERE user_id = ?', (user_id,)).fetchall()
    categories_by_id = {cat['id']: cat for cat in categories}
    rules = load_category_rules(db, user_id)
    types = {bank['id']: bank['transaction_type'] for bank in bank_rows}
    bank_by_id = {bank['id']: bank for bank in bank_rows}
    used_bank, used_wallet = set(), set()
    categorized = 0
    for _, _, bank_id, index in sorted(pairs):
        if bank_id in used_bank or index in used_wallet:
            continue
        used_bank.add(bank_id)
        used_wallet.add(index)
        wallet = wallet_rows[index]
        category_id, _ = match_import_category(
            user_id, rules, categories, wallet['description'], wallet['payee'], wallet['category_text'],
            amount=wallet['amount'],
        )
        category = categories_by_id.get(category_id)
        refund = wallet.get('refund_of') is not None and types[bank_id] == 'income'
        if refund:
            bank = bank_by_id[bank_id]
            category_id = refunded_purchase_category(
                db, user_id, bank['account_id'], wallet['refund_of'], wallet['payee'], bank['amount'], bank['date'],
            ) or (category_id if category and category['category_type'] == 'expense' else None)
            category = categories_by_id.get(category_id)
        if category and (refund or category['category_type'] == types[bank_id]):
            db.execute('UPDATE transactions SET category_id = ? WHERE id = ? AND user_id = ?',
                       (category_id, bank_id, user_id))
            categorized += 1
    return categorized


def build_bank_import_plan(db, user_id, source, settings):
    """Load all source files, apply settings, and return everything the preview
    shows and the confirm step executes (single shared code path)."""
    config = BANK_IMPORT_SOURCES[source]
    data = load_bank_source_rows(source)
    accounts = {
        account['id']: account
        for account in db.execute('SELECT * FROM accounts WHERE user_id = ?', (user_id,)).fetchall()
    }

    from_date = (settings.get('from_date') or '').strip()
    currency_accounts = settings.get('currency_accounts') or {}
    if source == 'revolut_bank' and not from_date:
        # First import: take over from the wallet cURL sync on its newest day.
        from_date = revolut_wallet_last_date(db, user_id, currency_accounts.values()) or ''
        if from_date:
            settings['from_date'] = from_date
    bank_feed_from = revolut_bank_feed_from(db, user_id) if source == 'revolut' else None
    skipped_bank_feed = 0
    # Once the bank feed is on, every wallet cash row (of any day or currency, mapped
    # or not) lends its category to the same move in the feed, which has none.
    wallet_cash_rows = [row for row in data['rows'] if not row.get('fund_pocket')] if bank_feed_from else []
    enabled_currencies = set(settings.get('enabled_currencies') or [])
    transfer_patterns = [
        pattern.lower() for pattern in (settings.get('transfer_patterns') or []) if pattern
    ]

    prepared = []
    currency_stats = {}
    skipped_unmapped = 0
    skipped_before_date = 0
    pattern_transfers = 0
    # Revolut fund pockets go to their holding instead of the cash account.
    funds_to_holdings = bool(
        config['investments'] and settings.get('create_investments') and settings.get('investment_account_id')
    )
    fund_rows_moved = 0
    # Revolut's credit card, once mapped to an account of its own: its pocket's rows
    # are booked there and its repayments become transfers (from credit_from_date).
    card_account = accounts.get(settings.get('credit_account_id')) if config.get('credit_card') else None
    card_from = max(from_date, settings.get('credit_from_date') or '')

    for row in data['rows']:
        if funds_to_holdings and row.get('fund_pocket'):
            fund_rows_moved += 1
            continue
        if row.get('card_repayment') and card_account and row['date'] >= card_from:
            row = {**row, 'transaction_type': 'transfer'}
        if bank_feed_from and row['date'] >= bank_feed_from and not row.get('fund_pocket'):
            # The bank feed brings Revolut's cash from its cut-over date.
            skipped_bank_feed += 1
            continue
        # User-configured patterns (e.g. the Iberia Cards bill debit) force
        # transfer type so the same money isn't counted as expense twice.
        pattern_forced = False
        if row['transaction_type'] != 'transfer' and transfer_patterns:
            row_text = f"{row['description']} {row['payee']}".lower()
            if any(pattern in row_text for pattern in transfer_patterns):
                row = {**row, 'transaction_type': 'transfer'}
                pattern_forced = True
        # Rows map to accounts by currency, or by bank account (IBAN) for
        # open-banking sources; 'currency' in the stats is that mapping key.
        currency = row.get('mapping_key') or row['currency']
        stats = currency_stats.setdefault(currency, {
            'currency': currency,
            'amount_currency': row['currency'],
            'count': 0,
            'kept': 0,
            'income': Decimal('0'),
            'expense': Decimal('0'),
            'transfers': 0,
            'account_id': None,
            'account_name': None,
            'enabled': False,
            'currency_mismatch': False,
        })
        stats['count'] += 1

        if config['multi_currency']:
            account_id = currency_accounts.get(currency)
            enabled = currency in enabled_currencies
        else:
            account_id = settings.get('account_id')
            enabled = True

        account = accounts.get(account_id) if account_id else None
        if account:
            stats['account_id'] = account['id']
            stats['account_name'] = account['name']
            stats['currency_mismatch'] = normalize_currency(account['currency']) != row['currency']
        stats['enabled'] = enabled

        if not account or not enabled:
            skipped_unmapped += 1
            continue
        if from_date and row['date'] < from_date:
            skipped_before_date += 1
            continue

        stats['kept'] += 1
        if row['transaction_type'] == 'income':
            stats['income'] += row['amount']
        elif row['transaction_type'] == 'expense':
            stats['expense'] += row['amount']
        else:
            stats['transfers'] += 1
            if pattern_forced:
                pattern_transfers += 1

        prepared_row = {**row, 'account_id': account['id']}
        # Source-level default category (e.g. Edenred food/transport) applied to
        # spending rows that the parser left uncategorised; a matching user rule
        # in upsert_bank_transactions still takes precedence.
        if config.get('default_category') and not prepared_row['category_text'] and row['transaction_type'] == 'expense':
            prepared_row['category_text'] = config['default_category']
        prepared.append(prepared_row)

    card_plan = None
    if card_account:
        card_rows = [
            row for row in data.get('card_rows', [])
            if row['date'] >= card_from and row['currency'] == normalize_currency(card_account['currency'])
        ]
        prepared.extend({**row, 'account_id': card_account['id']} for row in card_rows)
        first = card_rows[0] if card_rows else None
        card_plan = {
            'account_id': card_account['id'],
            'account_name': card_account['name'],
            'currency': normalize_currency(card_account['currency']),
            'count': len(card_rows),
            'repayments': sum(1 for row in card_rows if row['card_repayment']),
            # What the card owed before its first row here, and after its last.
            'opening': first['balance'] - first['amount'] if first and first['balance'] is not None else None,
            'balance': card_rows[-1]['balance'] if card_rows else None,
        }

    if source == 'revolut_bank' and from_date:
        # On the cut-over day the wallet sync may have booked some rows already.
        before = len(prepared)
        prepared = drop_rows_booked_by_wallet_sync(db, user_id, prepared, from_date)
        skipped_bank_feed = before - len(prepared)

    # Count old-script imports (raw Revolut id) that the confirm step will
    # migrate in place to the new legId-based ids.
    legacy_matches = 0
    if source == 'revolut' and prepared:
        mapped_account_ids = {row['account_id'] for row in prepared}
        placeholders = ','.join('?' for _ in mapped_account_ids)
        existing_ids = {
            row['id_transaction'] for row in db.execute(
                f'''SELECT id_transaction FROM transactions
                    WHERE user_id = ? AND account_id IN ({placeholders})
                      AND id_transaction IS NOT NULL''',
                (user_id, *mapped_account_ids),
            ).fetchall()
        }
        seen_legacy = set()
        for row in prepared:
            legacy_id = row.get('legacy_id')
            if (
                legacy_id
                and legacy_id not in seen_legacy
                and row['id_transaction'] not in existing_ids
                and legacy_id in existing_ids
            ):
                legacy_matches += 1
                seen_legacy.add(legacy_id)

    investment_plan = None
    if config['investments'] and settings.get('create_investments') and settings.get('investment_account_id'):
        investment_account_id = settings['investment_account_id']
        investment_rows = [
            row for row in data['investment_rows']
            if not from_date or row['date'] >= from_date
        ]
        existing_ops = {
            row['id_transaction'] for row in db.execute(
                '''SELECT id_transaction FROM investment_operations
                   WHERE user_id = ? AND id_transaction IS NOT NULL''',
                (user_id,),
            ).fetchall()
        }
        existing_isins = {
            normalize_isin(row['isin']) for row in db.execute(
                'SELECT isin FROM investment_holdings WHERE user_id = ? AND account_id = ?',
                (user_id, investment_account_id),
            ).fetchall() if row['isin']
        }
        # A fund's daily return (RETURN) is never an operation: it only sets a valuation.
        operation_rows = [row for row in investment_rows if row['operation'] != 'RETURN']
        new_rows = [row for row in operation_rows if row['id_transaction'] not in existing_ops]
        investment_account = accounts.get(investment_account_id)
        if source in ('revolut', 'revolut_bank'):
            existing_names = {
                row['asset_name'] for row in db.execute(
                    'SELECT asset_name FROM investment_holdings WHERE user_id = ? AND account_id = ?',
                    (user_id, investment_account_id),
                ).fetchall()
            }
            new_holdings = sorted({row['name'] for row in new_rows if row['name'] not in existing_names})
        else:
            new_holdings = sorted({
                f"{row['name'] or row['symbol']} ({row['symbol']})"
                for row in new_rows if row['operation'] == 'BUY' and row['symbol'] not in existing_isins
            })
        investment_plan = {
            'account_id': investment_account_id,
            'account_name': investment_account['name'] if investment_account else None,
            'rows': investment_rows,
            'new_count': len(new_rows),
            'existing_count': len(operation_rows) - len(new_rows),
            'new_holdings': new_holdings,
            'fund_rows_moved': fund_rows_moved,
        }

    samples = list(reversed(prepared[-10:]))
    return {
        'source': source,
        'label': config['label'],
        'files': data['files'],
        'cross_file_duplicates': data['cross_file_duplicates'],
        'skipped_states': data['skipped'],
        'currencies': sorted(currency_stats.values(), key=lambda stats: -stats['count']),
        'rows': prepared,
        'skipped_unmapped': skipped_unmapped,
        'skipped_before_date': skipped_before_date,
        'skipped_bank_feed': skipped_bank_feed,
        'wallet_cash_rows': wallet_cash_rows,
        'pattern_transfers': pattern_transfers,
        'legacy_matches': legacy_matches,
        'investment_plan': investment_plan,
        'card_plan': card_plan,
        'samples': samples,
    }


def legacy_match(row):
    """The fallback id of a bank row for upsert_transaction_by_external_id: user-wide,
    or (id, account) when the old id was only unique within one bank account."""
    if not row.get('legacy_id'):
        return None
    return (row['legacy_id'], row['account_id']) if row.get('legacy_same_account') else row['legacy_id']


OWN_TRANSFER_WINDOW_DAYS = 3
# Banking boilerplate that says nothing about who is on the other side.
TRANSFER_TEXT_STOPWORDS = {
    'transfer', 'transfers', 'incoming', 'outgoing', 'payment', 'bizum', 'fertig', 'gesendet',
    'transferencia', 'recibida', 'recibido', 'emitida', 'emitido', 'traspaso', 'enviada', 'desde', 'para',
}


def transfer_name_words(transaction):
    """Words of a row's description and payee that can name a person (lowercase,
    accents folded, 4+ letters, minus banking boilerplate)."""
    text = unicodedata.normalize('NFKD', f"{transaction['description'] or ''} {transaction['payee'] or ''}")
    text = ''.join(ch for ch in text if not unicodedata.combining(ch)).lower()
    return set(re.findall(r'[a-z]{4,}', text)) - TRANSFER_TEXT_STOPWORDS


def pair_own_transfers(db, user_id, transaction_ids, internal_transfer_id=None):
    """Book an income/expense that is the other leg of an unlinked transfer in another
    account as a transfer, and link the two legs. Banks disagree on these: Trade
    Republic books money from Revolut as income, Revolut books money sent to Trade
    Republic as an expense. A pair needs the same currency, the opposite signed amount,
    dates at most OWN_TRANSFER_WINDOW_DAYS apart and two name words in common on both
    legs (between your own accounts both name you), and must be the only match for
    either leg. One of the two must be in `transaction_ids` (the rows just inserted),
    so a re-import never undoes a pair you split by hand. Returns the pairs linked."""
    transaction_ids = set(transaction_ids)
    if not transaction_ids:
        return 0
    candidates = db.execute(
        '''SELECT a.id AS a_id, a.transaction_type AS a_type, a.amount AS a_amount,
                  a.description AS a_description, a.payee AS a_payee,
                  b.id AS b_id, b.description AS b_description, b.payee AS b_payee
           FROM transactions a
           JOIN accounts aa ON aa.id = a.account_id
           JOIN transactions b ON b.user_id = a.user_id AND b.account_id != a.account_id
                AND b.transaction_type = 'transfer' AND b.transfer_peer_id IS NULL
                AND round(b.amount, 2) = round(CASE a.transaction_type WHEN 'income' THEN -a.amount ELSE a.amount END, 2)
                AND abs(julianday(b.date) - julianday(a.date)) <= ?
           JOIN accounts ab ON ab.id = b.account_id AND ab.currency = aa.currency
           WHERE a.user_id = ? AND a.transaction_type IN ('income', 'expense') AND a.transfer_peer_id IS NULL''',
        (OWN_TRANSFER_WINDOW_DAYS, user_id),
    ).fetchall()
    matches = [
        row for row in candidates
        if len(transfer_name_words({'description': row['a_description'], 'payee': row['a_payee']})
               & transfer_name_words({'description': row['b_description'], 'payee': row['b_payee']})) >= 2
    ]
    a_counts = defaultdict(int)
    b_counts = defaultdict(int)
    for row in matches:
        a_counts[row['a_id']] += 1
        b_counts[row['b_id']] += 1

    paired = 0
    for row in matches:
        if a_counts[row['a_id']] != 1 or b_counts[row['b_id']] != 1:
            continue
        if row['a_id'] not in transaction_ids and row['b_id'] not in transaction_ids:
            continue
        signed_amount = row['a_amount'] if row['a_type'] == 'income' else -row['a_amount']
        db.execute(
            '''UPDATE transactions SET transaction_type = 'transfer', amount = ?,
                      category_id = COALESCE(?, category_id), transfer_peer_id = ?
               WHERE id = ? AND user_id = ?''',
            (signed_amount, internal_transfer_id, row['b_id'], row['a_id'], user_id),
        )
        db.execute('UPDATE transactions SET transfer_peer_id = ? WHERE id = ? AND user_id = ?',
                   (row['a_id'], row['b_id'], user_id))
        paired += 1
    return paired


def upsert_bank_transactions(db, user_id, prepared_rows):
    """Insert/update normalized bank rows. Matches by id_transaction (user-wide,
    so remapping a currency to another account moves rows instead of duplicating
    them), falling back to the old converter script's raw Revolut id, which is
    migrated in place to the new id."""
    categories = db.execute(
        'SELECT * FROM categories WHERE user_id = ? ORDER BY category_type, name',
        (user_id,),
    ).fetchall()
    categories_by_id = {cat['id']: cat for cat in categories}
    internal_transfer_id = next(
        (cat['id'] for cat in categories
         if cat['category_type'] == 'transfer' and cat['name'].lower() == 'transferencia interna'), None)
    rules = load_category_rules(db, user_id)

    counts = {'inserted': 0, 'updated': 0, 'migrated': 0}
    errors = []
    inserted_ids = []
    new_refunds = []

    for row in prepared_rows:
        try:
            category_text = row['category_text']
            matched_category_id, by_rule = match_import_category(
                user_id, rules, categories, row['description'], row['payee'], category_text,
                amount=row['amount'],
            )

            transaction_type = row['transaction_type']
            matched_category = categories_by_id.get(matched_category_id)
            # Transfer categories force transfer type, but never downgrade a row the
            # parser already marked as transfer. The bank's own "transfers" label gives
            # way only to a user rule (rent paid by transfer stays an expense), not to a
            # category whose name merely resembles the label.
            if transaction_type != 'transfer' and (
                (matched_category and matched_category['category_type'] == 'transfer')
                or (not by_rule and is_transfer_like_category(category_text))
            ):
                transaction_type = 'transfer'
            # Every transfer is an internal transfer, whatever the bank calls it. A rule
            # for another category (Saveback's income, say) must not claim a transfer
            # leg the parser itself marked.
            if transaction_type == 'transfer' and (
                not matched_category_id
                or (row['transaction_type'] == 'transfer'
                    and matched_category and matched_category['category_type'] != 'transfer')
            ):
                matched_category_id = internal_transfer_id or matched_category_id

            outcome = upsert_transaction_by_external_id(
                db, user_id,
                {
                    'account_id': row['account_id'],
                    'category_id': matched_category_id,
                    'transaction_type': transaction_type,
                    'amount': float(row['amount']),
                    'description': row['description'],
                    'payee': row['payee'],
                    'date': row['date'],
                    'id_transaction': row['id_transaction'],
                },
                # User-wide match: remapping a currency to another account moves
                # rows instead of duplicating them; legacy ids migrate in place.
                [row['id_transaction'], legacy_match(row)],
            )
            counts[outcome] += 1
            if outcome == 'inserted':
                inserted_ids.append(db.execute(
                    'SELECT id FROM transactions WHERE user_id = ? AND id_transaction = ? ORDER BY id DESC LIMIT 1',
                    (user_id, row['id_transaction']),
                ).fetchone()['id'])
                if transaction_type == 'income' and row.get('refund_of') is not None:
                    new_refunds.append((inserted_ids[-1], row))
        except Exception as exc:
            errors.append(f"{row.get('id_transaction', '?')}: {exc}")

    # A new refund takes the category of the purchase it reverses, which may only
    # have come in with this same import; a re-import leaves a refund's category alone.
    for transaction_id, row in new_refunds:
        category_id = refunded_purchase_category(
            db, user_id, row['account_id'], row['refund_of'], row['payee'], row['amount'], row['date'])
        if category_id:
            db.execute('UPDATE transactions SET category_id = ? WHERE id = ? AND user_id = ?',
                       (category_id, transaction_id, user_id))

    # A transfer between own accounts that one bank books as income or expense.
    pair_own_transfers(db, user_id, inserted_ids, internal_transfer_id)
    return counts['inserted'], counts['updated'], counts['migrated'], errors


def tr_decimal_magnitude(text):
    """Absolute value of a Trade Republic fee/tax cell (the export signs them negative)."""
    try:
        return abs(Decimal((text or '').strip() or '0')).quantize(DECIMAL_MONEY_PLACES)
    except InvalidOperation:
        return Decimal('0')


def import_revolut_fund_ops(db, user_id, investment_account_id, fund_rows):
    """Book Revolut money-market fund movements on one Money Market Fund holding per
    currency: each new movement is a deposit or withdrawal, and the pocket's balance
    after a day's last movement is that day's valuation, so the returns earned
    between movements show up. A RETURN row (a day's return listed by the pocket's
    own feed) is no operation: only its balance counts, as that day's valuation.
    The first movement of a holding also books what the
    pocket held before it as an opening deposit. Idempotent by id_transaction (and
    one valuation per day). Returns (created, skipped, holdings_created)."""
    created = skipped = holdings_created = 0
    existing_ops = {
        row['id_transaction'] for row in db.execute(
            'SELECT id_transaction FROM investment_operations WHERE user_id = ? AND id_transaction IS NOT NULL',
            (user_id,),
        ).fetchall()
    }
    by_currency = defaultdict(list)
    for row in fund_rows:
        by_currency[row['currency']].append(row)

    for currency, rows in by_currency.items():
        rows.sort(key=lambda row: (row['date'], row.get('datetime') or '', row['id_transaction']))
        name = REVOLUT_FUND_HOLDING_NAME.format(currency=currency)
        holding = db.execute(
            '''SELECT * FROM investment_holdings
               WHERE user_id = ? AND account_id = ? AND asset_name = ? AND asset_class = 'Money Market Fund'
               ORDER BY id LIMIT 1''',
            (user_id, investment_account_id, name),
        ).fetchone()
        if not holding:
            cursor = db.execute(
                '''INSERT INTO investment_holdings
                   (user_id, account_id, asset_name, ticker, isin, asset_class, currency, quantity, avg_cost,
                    current_price, updated_at)
                   VALUES (?, ?, ?, '', '', 'Money Market Fund', ?, 1, 0, 0, CURRENT_TIMESTAMP)''',
                (user_id, investment_account_id, name, currency),
            )
            holding = db.execute('SELECT * FROM investment_holdings WHERE id = ?', (cursor.lastrowid,)).fetchone()
            holdings_created += 1

        def book(op_id, operation_type, amount, date, note, holding=holding, currency=currency):
            apply_total_value_flow(db, user_id, holding, operation_type, amount, date)
            db.execute(
                '''INSERT INTO investment_operations
                   (user_id, account_id, holding_id, operation_type, amount, currency, note, operation_date,
                    id_transaction)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (user_id, investment_account_id, holding['id'], operation_type, float(amount), currency, note, date,
                 op_id),
            )
            existing_ops.add(op_id)

        has_history = db.execute('SELECT 1 FROM investment_operations WHERE user_id = ? AND holding_id = ? LIMIT 1',
                                 (user_id, holding['id'])).fetchone()
        if not has_history:
            # A holding valued by hand until now (the USD/GBP funds, which the wallet
            # export leaves out): the pocket's own history replaces the typed-in money
            # put in, and its value too unless a hand valuation holds it.
            has_valuation = db.execute('SELECT 1 FROM investment_valuations WHERE user_id = ? AND holding_id = ? LIMIT 1',
                                       (user_id, holding['id'])).fetchone()
            db.execute(
                f'''UPDATE investment_holdings SET quantity = 1, avg_cost = 0{'' if has_valuation else ', current_price = 0'}
                    WHERE id = ? AND user_id = ?''',
                (holding['id'], user_id),
            )
        first = rows[0]
        opening = Decimal(0)
        if first['balance'] is not None:
            opening = first['balance'] - (-first['amount'] if first['operation'] == 'WITHDRAWAL' else first['amount'])
        opening_id = f"{first['id_transaction']}_opening"
        if not has_history and opening > 0 and opening_id not in existing_ops:
            book(opening_id, 'deposit', opening, first['date'], 'Revolut fund balance before its first exported movement')
            created += 1

        claimed = set()

        def booked_by_other_feed(row, holding=holding, claimed=claimed):
            """The same move already booked by the other Revolut feed (wallet cURL
            'rev_' or bank feed 'rvb_'): same holding, type and amount within 3 days,
            each booked move matching one row at most."""
            own_prefix = row['id_transaction'][:4]
            for match in db.execute(
                '''SELECT id FROM investment_operations
                   WHERE user_id = ? AND holding_id = ? AND operation_type = ? AND ABS(amount - ?) < 0.005
                     AND ABS(julianday(operation_date) - julianday(?)) <= 3
                     AND substr(id_transaction, 1, 4) IN ('rev_', 'rvb_') AND substr(id_transaction, 1, 4) != ?
                     AND id_transaction NOT LIKE '%_opening'
                   ORDER BY ABS(julianday(operation_date) - julianday(?)), id''',
                (user_id, holding['id'], 'deposit' if row['operation'] == 'DEPOSIT' else 'withdrawal',
                 float(row['amount']), row['date'], own_prefix, row['date']),
            ).fetchall():
                if match['id'] not in claimed:
                    claimed.add(match['id'])
                    return True
            return False

        last_of_day = {row['date']: row['id_transaction'] for row in rows}
        for row in rows:
            if row['operation'] == 'RETURN':
                pass
            elif row['id_transaction'] in existing_ops or booked_by_other_feed(row):
                skipped += 1
            else:
                book(row['id_transaction'], 'deposit' if row['operation'] == 'DEPOSIT' else 'withdrawal',
                     row['amount'], row['date'], 'Revolut money-market fund')
                created += 1
            # A day's balance is booked after its last movement (when there is one).
            if row['balance'] is not None and last_of_day[row['date']] == row['id_transaction'] and not db.execute(
                'SELECT 1 FROM investment_valuations WHERE user_id = ? AND holding_id = ? AND valuation_date = ?',
                (user_id, holding['id'], row['date']),
            ).fetchone():
                current = db.execute('SELECT * FROM investment_holdings WHERE id = ?', (holding['id'],)).fetchone()
                apply_mintos_evolution(db, user_id, current, row['date'], row['balance'], note='Revolut fund balance')
    return created, skipped, holdings_created


def get_tr_holding(db, user_id, investment_account_id, row, create):
    """(holding, created) for a Trade Republic row: the holding with its ISIN, or
    the account's 'Cash' holding for interest/Saveback. Created only if `create`."""
    if row['operation'] in TRADE_REPUBLIC_RETURN_TYPES:
        holding = db.execute(
            """SELECT * FROM investment_holdings
               WHERE user_id = ? AND account_id = ? AND asset_class = 'Cash' AND asset_name = ?""",
            (user_id, investment_account_id, TRADE_REPUBLIC_RETURNS_HOLDING),
        ).fetchone()
        name, isin, asset_class = TRADE_REPUBLIC_RETURNS_HOLDING, '', 'Cash'
    else:
        holding = db.execute(
            'SELECT * FROM investment_holdings WHERE user_id = ? AND account_id = ? AND isin = ?',
            (user_id, investment_account_id, row['symbol']),
        ).fetchone() if row['symbol'] else None
        if not holding and row['operation'] in TRADE_REPUBLIC_SWITCH_TYPES:
            # Fund switches name the fund, often without its ISIN.
            holding = db.execute(
                """SELECT * FROM investment_holdings
                   WHERE user_id = ? AND account_id = ? AND asset_class != 'Cash'
                     AND LOWER(TRIM(asset_name)) = LOWER(?)
                   ORDER BY id LIMIT 1""",
                (user_id, investment_account_id, row['name']),
            ).fetchone()
        name = row['name'] or row['symbol']
        isin = row['symbol']
        asset_class = TRADE_REPUBLIC_ASSET_CLASS_MAP.get(row['asset_class'], 'ETF')
    if holding or not create:
        return holding, False
    cursor = db.execute(
        '''INSERT INTO investment_holdings
           (user_id, account_id, asset_name, ticker, isin, asset_class, currency,
            quantity, avg_cost, current_price, updated_at)
           VALUES (?, ?, ?, '', ?, ?, ?, 0, 0, 0, CURRENT_TIMESTAMP)''',
        (user_id, investment_account_id, name, isin, asset_class, row['currency']),
    )
    return db.execute('SELECT * FROM investment_holdings WHERE id = ?', (cursor.lastrowid,)).fetchone(), True


def import_tr_investment_ops(db, user_id, investment_account_id, investment_rows):
    """Create buy/sell/dividend operations (and holdings as needed) from Trade
    Republic rows. Interest and Saveback rewards become dividends of the 'Cash'
    holding; a fund switch is a sell and a buy that carry the cost basis over
    (no realized gain). Idempotent via investment_operations.id_transaction.
    Returns (created, already imported, holdings created, not applicable)."""
    ops_created = 0
    ops_skipped = 0
    ops_unapplied = 0
    holdings_created = 0
    switched_costs = {}  # SWITCH_OUT id -> cost basis it took from the old fund

    for row in investment_rows:
        existing = db.execute(
            'SELECT id FROM investment_operations WHERE user_id = ? AND id_transaction = ?',
            (user_id, row['id_transaction']),
        ).fetchone()
        if existing:
            ops_skipped += 1
            continue

        operation = row['operation']
        fee = tr_decimal_magnitude(row.get('fee'))
        tax = tr_decimal_magnitude(row.get('tax'))
        quantity = price = realized_gain = None

        if operation in ('BUY', 'SELL') or operation in TRADE_REPUBLIC_SWITCH_TYPES:
            try:
                quantity = Decimal(row['shares']).quantize(DECIMAL_QUANTITY_PLACES)
                price = Decimal(row['price']).quantize(DECIMAL_MONEY_PLACES)
            except InvalidOperation:
                ops_unapplied += 1
                continue
            fund_known = row['symbol'] or (operation in TRADE_REPUBLIC_SWITCH_TYPES and row['name'])
            if quantity <= 0 or price <= 0 or not fund_known:
                ops_unapplied += 1
                continue

        # Sells and dividends only apply to a holding that already exists.
        holding, created = get_tr_holding(
            db, user_id, investment_account_id, row, create=operation not in ('SELL', 'SWITCH_OUT', 'DIVIDEND'),
        )
        holdings_created += created

        if operation in TRADE_REPUBLIC_SWITCH_TYPES and holding and not created and db.execute(
            r'''SELECT 1 FROM investment_operations
                WHERE user_id = ? AND holding_id = ? AND operation_type = ?
                  AND (id_transaction IS NULL OR id_transaction NOT LIKE 'tr\_%' ESCAPE '\')
                  AND ABS(quantity - ?) <= 0.0001
                  AND ABS(julianday(operation_date) - julianday(?)) <= 3''',
            (user_id, holding['id'], 'sell' if operation == 'SWITCH_OUT' else 'buy', float(quantity), row['date']),
        ).fetchone():
            # Booked by hand before the sync knew switches: don't move the units twice.
            ops_skipped += 1
            continue

        if operation in ('BUY', 'SWITCH_IN'):
            if operation == 'BUY':
                # The fee is part of what the units cost.
                amount = (quantity * price + fee).quantize(DECIMAL_MONEY_PLACES)
            else:
                # The new units cost what the switched-out ones did (from this run,
                # or an earlier one); at market value if that leg wasn't applied.
                out_id = row['id_transaction'].removesuffix('_to') + '_from'
                moved = switched_costs.get(out_id)
                if moved is None:
                    out_op = db.execute(
                        'SELECT amount FROM investment_operations WHERE user_id = ? AND id_transaction = ?',
                        (user_id, out_id),
                    ).fetchone()
                    moved = Decimal(str(out_op['amount'])) if out_op else quantity * price
                amount = moved.quantize(DECIMAL_MONEY_PLACES)
            old_qty = Decimal(str(holding['quantity'] or 0)).quantize(DECIMAL_QUANTITY_PLACES)
            old_avg = Decimal(str(holding['avg_cost'] or 0)).quantize(DECIMAL_MONEY_PLACES)
            new_qty = (old_qty + quantity).quantize(DECIMAL_QUANTITY_PLACES)
            new_avg = (((old_qty * old_avg) + amount) / new_qty).quantize(DECIMAL_MONEY_PLACES) if new_qty > 0 else Decimal('0')
            new_price = trade_price_or_current(db, holding, row['date'], price)
            db.execute(
                '''UPDATE investment_holdings
                   SET quantity = ?, avg_cost = ?, current_price = ?, updated_at = CURRENT_TIMESTAMP
                   WHERE id = ? AND user_id = ?''',
                (float(new_qty), float(new_avg), float(new_price), holding['id'], user_id),
            )
            operation_type = 'buy'
        elif operation in ('SELL', 'SWITCH_OUT'):
            old_qty = Decimal(str(holding['quantity'] or 0)).quantize(DECIMAL_QUANTITY_PLACES) if holding else Decimal('0')
            if not holding or quantity - old_qty > FRACTIONAL_TOLERANCE:
                ops_unapplied += 1
                continue
            old_avg = Decimal(str(holding['avg_cost'] or 0)).quantize(DECIMAL_MONEY_PLACES)
            new_qty = old_qty - quantity
            if abs(new_qty) <= FRACTIONAL_TOLERANCE:
                new_qty = Decimal('0')
            if operation == 'SELL':
                amount = (quantity * price).quantize(DECIMAL_MONEY_PLACES)
                realized_gain = ((price - old_avg) * quantity - fee - tax).quantize(DECIMAL_MONEY_PLACES)
            else:
                # Not a sale: the units' cost basis moves on to the new fund.
                amount = (quantity * old_avg).quantize(DECIMAL_MONEY_PLACES)
                realized_gain = Decimal('0')
                switched_costs[row['id_transaction']] = amount
            new_price = trade_price_or_current(db, holding, row['date'], price)
            db.execute(
                '''UPDATE investment_holdings
                   SET quantity = ?, current_price = ?, updated_at = CURRENT_TIMESTAMP
                   WHERE id = ? AND user_id = ?''',
                (float(new_qty.quantize(DECIMAL_QUANTITY_PLACES)), float(new_price), holding['id'], user_id),
            )
            operation_type = 'sell'
        else:
            # Dividends, interest and Saveback: the export amount is gross, the tax withheld.
            amount = (Decimal(row['amount']) - tax).quantize(DECIMAL_MONEY_PLACES)
            if amount <= 0:
                ops_unapplied += 1
                continue
            operation_type = 'dividend'

        note = {
            'INTEREST_PAYMENT': 'Trade Republic interest',
            'BENEFITS_SAVEBACK': 'Trade Republic Saveback',
            'SWITCH_OUT': 'Trade Republic fund switch (cost basis moved to the new fund)',
            'SWITCH_IN': 'Trade Republic fund switch (cost basis from the old fund)',
        }.get(operation, 'Imported from Trade Republic')
        db.execute(
            '''INSERT INTO investment_operations
               (user_id, account_id, holding_id, operation_type, quantity, price_per_unit,
                amount, currency, is_reinvested, realized_gain, note, operation_date, id_transaction)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)''',
            (
                user_id,
                investment_account_id,
                holding['id'] if holding else None,
                operation_type,
                float(quantity) if quantity else None,
                float(price) if price else None,
                float(amount),
                row['currency'],
                float(realized_gain) if realized_gain is not None else None,
                note,
                row['date'],
                row['id_transaction'],
            ),
        )
        ops_created += 1

    return ops_created, ops_skipped, holdings_created, ops_unapplied


def parse_bank_import_settings_from_form(source):
    form = request.form
    config = BANK_IMPORT_SOURCES[source]
    from_date = (form.get('from_date') or '').strip() or None
    transfer_patterns = [
        line.strip() for line in (form.get('transfer_patterns') or '').splitlines() if line.strip()
    ]
    if config['multi_currency']:
        currency_accounts = {}
        enabled_currencies = []
        for currency in form.getlist('currencies'):
            currency = normalize_currency(currency)
            if form.get(f'enabled_{currency}') == 'on':
                enabled_currencies.append(currency)
            account_id = form.get(f'account_{currency}', type=int)
            if account_id:
                currency_accounts[currency] = account_id
        settings = {
            'currency_accounts': currency_accounts,
            'enabled_currencies': enabled_currencies,
            'from_date': from_date,
            'transfer_patterns': transfer_patterns,
        }
    else:
        settings = {
            'account_id': form.get('account_id', type=int),
            'from_date': from_date,
            'transfer_patterns': transfer_patterns,
        }
    if config['investments']:
        settings['investment_account_id'] = form.get('investment_account_id', type=int)
        settings['create_investments'] = form.get('create_investments') == 'on'
    if config.get('credit_card'):
        settings['credit_account_id'] = form.get('credit_account_id', type=int)
        settings['credit_from_date'] = (form.get('credit_from_date') or '').strip() or None
    return settings


def validate_bank_import_settings(db, user_id, source, settings):
    """Normalize settings (JSON round-trips may stringify ids) and verify account
    ownership. Returns an error message or None."""
    config = BANK_IMPORT_SOURCES[source]
    account_ids = set()
    if config['multi_currency']:
        try:
            settings['currency_accounts'] = {
                normalize_currency(currency): int(account_id)
                for currency, account_id in (settings.get('currency_accounts') or {}).items()
                if account_id
            }
        except (TypeError, ValueError):
            return 'Invalid account mapping.'
        settings['enabled_currencies'] = [
            normalize_currency(currency) for currency in (settings.get('enabled_currencies') or [])
        ]
        if not any(
            currency in settings['currency_accounts']
            for currency in settings['enabled_currencies']
        ):
            return 'Map at least one enabled currency to an account.'
        account_ids.update(settings['currency_accounts'].values())
    else:
        try:
            settings['account_id'] = int(settings.get('account_id') or 0) or None
        except (TypeError, ValueError):
            return 'Invalid account selected.'
        if not settings['account_id']:
            return f"Select a target account for {config['label']}."
        account_ids.add(settings['account_id'])
    if config['investments']:
        try:
            settings['investment_account_id'] = int(settings.get('investment_account_id') or 0) or None
        except (TypeError, ValueError):
            return 'Invalid investment account selected.'
        settings['create_investments'] = bool(settings.get('create_investments'))
        if settings['create_investments']:
            if not settings['investment_account_id']:
                return 'Select an investment account or disable investment creation.'
            valid_investment_ids = {acc['id'] for acc in get_investment_accounts(db, user_id)}
            if settings['investment_account_id'] not in valid_investment_ids:
                return 'Invalid investment account selected.'
    else:
        settings['create_investments'] = False
    if config.get('credit_card'):
        try:
            settings['credit_account_id'] = int(settings.get('credit_account_id') or 0) or None
        except (TypeError, ValueError):
            return 'Invalid credit card account selected.'
        if settings['credit_account_id'] in account_ids:
            return 'Pick an account of its own for the credit card.'
        if settings['credit_account_id']:
            account_ids.add(settings['credit_account_id'])
        if settings.get('credit_from_date'):
            try:
                settings['credit_from_date'] = parse_import_date(settings['credit_from_date'])
            except ValueError:
                return 'Invalid credit card from date.'
        else:
            settings['credit_from_date'] = None

    if account_ids:
        placeholders = ','.join('?' for _ in account_ids)
        owned = {
            row['id'] for row in db.execute(
                f'SELECT id FROM accounts WHERE user_id = ? AND id IN ({placeholders})',
                (user_id, *account_ids),
            ).fetchall()
        }
        if account_ids - owned:
            return 'Invalid account selected.'

    if settings.get('from_date'):
        try:
            settings['from_date'] = parse_import_date(settings['from_date'])
        except ValueError:
            return 'Invalid from date.'
    else:
        settings['from_date'] = None

    settings['transfer_patterns'] = [
        str(pattern).strip() for pattern in (settings.get('transfer_patterns') or [])
        if str(pattern).strip()
    ]
    return None


def build_bank_import_context(db, user_id):
    accounts = db.execute(
        'SELECT * FROM accounts WHERE user_id = ? ORDER BY name', (user_id,)
    ).fetchall()
    investment_accounts = get_investment_accounts(db, user_id)
    sources = {}
    for source, config in BANK_IMPORT_SOURCES.items():
        settings = get_user_setting(db, user_id, f'bank_import.{source}', {}) or {}
        if 'transfer_patterns' not in settings:
            settings['transfer_patterns'] = list(config.get('default_transfer_patterns', []))
        entry = {
            'label': config['label'],
            'folder': config['folder'].replace(os.sep, '/'),
            'extensions': config['extensions'],
            'multi_currency': config['multi_currency'],
            'investments': config['investments'],
            'credit_card': config.get('credit_card', False),
            'investments_default': config.get('investments_default', True),
            'investments_label': config.get(
                'investments_label', 'Also create investment operations (settled BUY rows with shares & price)'),
            'archived': config.get('archived', False),
            'open_banking': bool(config.get('open_banking')),
            'files': list_bank_import_files(source),
            'currencies': [],
            'error': None,
            'settings': settings,
        }
        try:
            data = load_bank_source_rows(source)
            counts = defaultdict(int)
            for row in data['rows']:
                counts[row.get('mapping_key') or row['currency']] += 1
            entry['currencies'] = [
                {'currency': currency, 'count': counts[currency]}
                for currency in sorted(counts, key=lambda cur: -counts[cur])
            ]
        except ValueError as exc:
            entry['error'] = str(exc)
        sources[source] = entry
    return accounts, investment_accounts, sources


IMPORT_TABS = ('statements', 'csv', 'backup')


def render_import_page(tab=None, bank_preview=None, mintos_preview=None):
    """The Import page, a tab per kind of file: the statements of the bank sources
    and Mintos (whose confirmed settings the Sync page imports with), a CSV file of
    one account, and backups. bank_preview is the (source, settings, plan) and
    mintos_preview the (settings, plan) of an import waiting for confirmation."""
    db = get_db()
    user_id = current_user.id
    accounts, investment_accounts, sources = build_bank_import_context(db, user_id)
    mintos = build_mintos_import_context(db, user_id)
    preview = preview_source = preview_settings_json = None
    if bank_preview:
        preview_source, settings, preview = bank_preview
        # Show the submitted (not yet saved) settings for the previewed source.
        sources[preview_source]['settings'] = settings
        preview_settings_json = json.dumps(settings)
    if mintos_preview:
        mintos['settings'], mintos['preview'] = mintos_preview
        mintos['preview_settings_json'] = json.dumps(mintos['settings'])
    return render_template(
        'import.html',
        tab=tab if tab in IMPORT_TABS else 'statements',
        accounts=accounts,
        investment_accounts=investment_accounts,
        sources=sources,
        preview=preview,
        preview_source=preview_source,
        preview_settings_json=preview_settings_json,
        mintos=mintos,
        categories=db.execute(
            'SELECT * FROM categories WHERE user_id = ? ORDER BY category_type, name', (user_id,)
        ).fetchall(),
        last_account_id=get_user_setting(db, user_id, 'csv_import_account_id'),
    )


@app.route('/import')
@login_required
def import_page():
    return render_import_page(request.args.get('tab'))


@app.route('/import/bank/preview', methods=['POST'])
@login_required
def bank_import_preview():
    db = get_db()
    source = request.form.get('source', '')
    if source not in BANK_IMPORT_SOURCES:
        flash('Unknown bank import source.', 'danger')
        return redirect(url_for('import_page'))

    config = BANK_IMPORT_SOURCES[source]
    upload = request.files.get('new_file')
    if upload and upload.filename:
        filename = secure_filename(upload.filename)
        if not filename.lower().endswith(config['extensions']):
            flash(f"Only {' / '.join(config['extensions'])} files can be added here.", 'danger')
            return redirect(url_for('import_page'))
        try:
            filename = store_checked_upload(
                upload, config['folder'], filename, bank_folder_file_check(config['folder']))
        except ValueError as exc:
            flash(str(exc), 'danger')
            return redirect(url_for('import_page'))
        flash(f"Added {filename} to the {config['label']} folder.", 'info')

    settings = parse_bank_import_settings_from_form(source)
    error = validate_bank_import_settings(db, current_user.id, source, settings)
    if error:
        flash(error, 'danger')
        return redirect(url_for('import_page'))

    try:
        plan = build_bank_import_plan(db, current_user.id, source, settings)
    except ValueError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('import_page'))

    return render_import_page(bank_preview=(source, settings, plan))


@app.route('/import/bank/confirm', methods=['POST'])
@login_required
def bank_import_confirm():
    db = get_db()
    source = request.form.get('source', '')
    if source not in BANK_IMPORT_SOURCES:
        flash('Unknown bank import source.', 'danger')
        return redirect(url_for('import_page'))

    try:
        settings = json.loads(request.form.get('settings_json') or '{}')
        if not isinstance(settings, dict):
            raise ValueError
    except ValueError:
        flash('Invalid import settings.', 'danger')
        return redirect(url_for('import_page'))

    error = validate_bank_import_settings(db, current_user.id, source, settings)
    if error:
        flash(error, 'danger')
        return redirect(url_for('import_page'))

    try:
        # Re-build from the files on disk: cookie sessions cannot carry the rows
        # and re-parsing ~2k rows is effectively free.
        result = run_bank_import(db, current_user.id, source, settings)
    except ValueError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('import_page'))

    flash_bank_import_result(source, result)
    return redirect(url_for('transactions'))


def run_bank_import(db, user_id, source, settings):
    """Import every file of a source with validated settings, save the settings
    and commit. Shared by the confirm step and the Sync page. Raises ValueError
    when the source files can't be read."""
    plan = build_bank_import_plan(db, user_id, source, settings)
    last_id = db.execute('SELECT COALESCE(MAX(id), 0) FROM transactions WHERE user_id = ?', (user_id,)).fetchone()[0]
    card = plan.get('card_plan')
    if card and card['opening'] and not db.execute(
            'SELECT 1 FROM transactions WHERE user_id = ? AND account_id = ? LIMIT 1', (user_id, card['account_id'])).fetchone():
        # The card's first import starting part-way: what it owed before its first row.
        db.execute('UPDATE accounts SET opening_balance = ? WHERE id = ? AND user_id = ? AND opening_balance = 0',
                   (float(card['opening']), card['account_id'], user_id))
    imported, updated, migrated, errors = upsert_bank_transactions(db, user_id, plan['rows'])
    bank_feed_categorized = categorize_bank_feed_from_wallet(db, user_id, plan['wallet_cash_rows']) \
        if plan['wallet_cash_rows'] else 0

    ops_created = ops_skipped = holdings_created = ops_unapplied = 0
    if plan['investment_plan'] and source in ('revolut', 'revolut_bank'):
        ops_created, ops_skipped, holdings_created = import_revolut_fund_ops(
            db, user_id, plan['investment_plan']['account_id'], plan['investment_plan']['rows']
        )
        # Fund-pocket legs imported as cash before investments were on are now the
        # holding's deposits and withdrawals: they leave the cash account. (The bank
        # feed's fund transfers are current-account legs: they stay.)
        fund_ids = [row['id_transaction'] for row in plan['investment_plan']['rows']] if source == 'revolut' else []
        mapped = list((settings.get('currency_accounts') or {}).values())
        for start in range(0, len(fund_ids) if mapped else 0, 500):
            chunk = fund_ids[start:start + 500]
            moved = [row['id'] for row in db.execute(
                f'''SELECT id FROM transactions
                    WHERE user_id = ? AND transaction_type = 'transfer'
                      AND account_id IN ({','.join('?' for _ in mapped)})
                      AND id_transaction IN ({','.join('?' for _ in chunk)})''',
                (user_id, *mapped, *chunk),
            ).fetchall()]
            if moved:
                marks = ','.join('?' for _ in moved)
                # The current-account legs stay: they are the money leaving cash.
                db.execute(f'UPDATE transactions SET transfer_peer_id = NULL WHERE user_id = ? AND transfer_peer_id IN ({marks})',
                           (user_id, *moved))
                db.execute(f'DELETE FROM transactions WHERE user_id = ? AND id IN ({marks})', (user_id, *moved))
    elif plan['investment_plan']:
        ops_created, ops_skipped, holdings_created, ops_unapplied = import_tr_investment_ops(
            db, user_id, plan['investment_plan']['account_id'], plan['investment_plan']['rows']
        )

    set_user_setting(db, user_id, f'bank_import.{source}', settings)
    # After the settings are saved: it reads the card and cash accounts from them.
    card_repayments_linked = link_revolut_card_repayments(db, user_id, last_id) \
        if source in ('revolut', 'revolut_bank') else 0
    record_files_imported(db, user_id, source)
    db.commit()
    return {
        'imported': imported,
        'updated': updated,
        'migrated': migrated,
        'errors': errors,
        'has_investments': bool(plan['investment_plan']),
        'ops_created': ops_created,
        'ops_skipped': ops_skipped,
        'holdings_created': holdings_created,
        'ops_unapplied': ops_unapplied,
        'bank_feed_categorized': bank_feed_categorized,
        'card_repayments_linked': card_repayments_linked,
        'card': card and {
            'account_name': card['account_name'], 'currency': card['currency'],
            'count': card['count'], 'expected_balance': card['balance'],
            'balance': get_account_current_balance(db, user_id, card['account_id']),
        },
    }


def link_revolut_card_repayments(db, user_id, new_after_id):
    """With Revolut's credit card mapped to an account, a repayment is a transfer
    from the current account into the card's: link each unlinked repayment leg in
    the card account to the row that paid it, booked until then as spending by the
    wallet sync ("Revolut credit card repayment") or the bank feed (the opposite
    amount in a Revolut cash account, at most OWN_TRANSFER_WINDOW_DAYS apart), and
    make that row a transfer. One of the two must be new in this import (id above
    `new_after_id`), so a pair split by hand stays split. Returns the pairs linked."""
    settings = get_user_setting(db, user_id, 'bank_import.revolut', None) or {}
    card_account_id = settings.get('credit_account_id')
    cash_account_ids = {
        account_id
        for key in ('bank_import.revolut', 'bank_import.revolut_bank')
        for account_id in ((get_user_setting(db, user_id, key, None) or {}).get('currency_accounts') or {}).values()
    } - {card_account_id}
    if not card_account_id or not cash_account_ids:
        return 0
    internal_transfer = db.execute(
        """SELECT id FROM categories WHERE user_id = ? AND category_type = 'transfer'
           AND lower(name) = 'transferencia interna'""", (user_id,)).fetchone()
    marks = ','.join('?' for _ in cash_account_ids)
    linked = 0
    for leg in db.execute(
        """SELECT t.id, t.amount, t.date, a.currency FROM transactions t JOIN accounts a ON a.id = t.account_id
           WHERE t.user_id = ? AND t.account_id = ? AND t.transaction_type = 'transfer'
             AND t.transfer_peer_id IS NULL AND t.amount > 0 AND t.description = ? ORDER BY t.date, t.id""",
        (user_id, card_account_id, REVOLUT_CREDIT_REPAYMENT_TEXT),
    ).fetchall():
        payment = db.execute(
            f"""SELECT t.id FROM transactions t JOIN accounts a ON a.id = t.account_id AND a.currency = ?
                WHERE t.user_id = ? AND t.account_id IN ({marks}) AND t.transfer_peer_id IS NULL
                  AND ((t.transaction_type = 'expense' AND round(t.amount, 2) = round(?, 2))
                       OR (t.transaction_type = 'transfer' AND round(t.amount, 2) = round(-?, 2)))
                  AND abs(julianday(t.date) - julianday(?)) <= ?
                  AND (t.id > ? OR ? > ?)
                ORDER BY t.description = ? DESC, abs(julianday(t.date) - julianday(?)), t.id LIMIT 1""",
            (leg['currency'], user_id, *cash_account_ids, leg['amount'], leg['amount'], leg['date'],
             OWN_TRANSFER_WINDOW_DAYS, new_after_id, leg['id'], new_after_id,
             REVOLUT_CREDIT_REPAYMENT_TEXT, leg['date']),
        ).fetchone()
        if not payment:
            continue
        db.execute(
            """UPDATE transactions SET transaction_type = 'transfer', amount = ?,
                      category_id = COALESCE(?, category_id), transfer_peer_id = ?
               WHERE id = ? AND user_id = ?""",
            (-leg['amount'], internal_transfer['id'] if internal_transfer else None, leg['id'], payment['id'], user_id),
        )
        db.execute('UPDATE transactions SET transfer_peer_id = ? WHERE id = ? AND user_id = ?',
                   (payment['id'], leg['id'], user_id))
        linked += 1
    return linked


def bank_import_result_messages(source, result):
    """(message, category) pairs summarising a run_bank_import result."""
    label = BANK_IMPORT_SOURCES[source]['label']
    messages = [(
        f"{label}: imported {result['imported']} new, updated {result['updated']} existing"
        + (f", migrated {result['migrated']} legacy" if result['migrated'] else '')
        + ' transactions.',
        'success',
    )]
    if result.get('bank_feed_categorized'):
        messages.append((
            f"{label}: categorized {result['bank_feed_categorized']} Revolut bank-feed transactions "
            'from the wallet export.',
            'success',
        ))
    if result['has_investments']:
        messages.append((
            f"Investments: created {result['ops_created']} operations"
            + (f" and {result['holdings_created']} holdings" if result['holdings_created'] else '')
            + (f", skipped {result['ops_skipped']} already imported" if result['ops_skipped'] else '')
            + (f"; {result['ops_unapplied']} could not be applied (sells without units or "
               "missing amounts)" if result.get('ops_unapplied') else '')
            + '.',
            'success' if result['ops_created'] or not result['ops_skipped'] else 'info',
        ))
    card = result.get('card')
    if card and card['count']:
        matches = card['expected_balance'] is None or abs(Decimal(str(card['balance'])) - card['expected_balance']) < Decimal('0.005')
        messages.append((
            f"Revolut credit card → {card['account_name']}: {card['count']} rows"
            + (f", {result['card_repayments_linked']} repayments linked as transfers" if result.get('card_repayments_linked') else '')
            + f"; the account stands at {format_currency(card['balance'], card['currency'])}"
            + ('.' if card['expected_balance'] is None else ', as Revolut says.' if matches
               else f", but Revolut says {format_currency(card['expected_balance'], card['currency'])}."),
            'success' if matches else 'warning',
        ))
    elif result.get('card_repayments_linked'):
        messages.append((
            f"{label}: linked {result['card_repayments_linked']} credit card repayments as transfers.", 'success'))
    errors = result['errors']
    if errors and len(errors) <= 5:
        messages.extend((error_message, 'danger') for error_message in errors)
    elif errors:
        messages.append((f'There were {len(errors)} errors during import.', 'danger'))
    return messages


def flash_bank_import_result(source, result):
    for message, category in bank_import_result_messages(source, result):
        flash(message, category)


def build_mintos_import_context(db, user_id):
    """The Mintos card of the Import page (its investment accounts are the page's)."""
    holdings = db.execute(
        '''SELECT h.id, h.account_id, h.asset_name, a.name AS account_name
           FROM investment_holdings h
           JOIN accounts a ON a.id = h.account_id
           WHERE h.user_id = ? AND h.asset_class = 'Mintos Lending'
           ORDER BY a.name, h.asset_name''',
        (user_id,),
    ).fetchall()
    return {
        'holdings': holdings,
        'files': list_mintos_files(),
        'settings': get_user_setting(db, user_id, 'mintos_import', {}) or {},
        'preview': None,
        'preview_settings_json': None,
    }


def parse_mintos_import_settings(db, user_id):
    """Read + validate the Mintos import form. Returns (settings, error)."""
    account_id = request.form.get('account_id', type=int)
    holding_id = request.form.get('holding_id', type=int)
    create_holding = request.form.get('create_holding') == 'on'
    if not account_id:
        return None, 'Select an investment account.'
    valid_account_ids = {acc['id'] for acc in get_investment_accounts(db, user_id)}
    if account_id not in valid_account_ids:
        return None, 'Invalid investment account selected.'
    if holding_id:
        owned = db.execute(
            '''SELECT id FROM investment_holdings
               WHERE id = ? AND user_id = ? AND account_id = ? AND asset_class = 'Mintos Lending' ''',
            (holding_id, user_id, account_id),
        ).fetchone()
        if not owned:
            return None, 'Invalid Mintos holding selected.'
    return {'account_id': account_id, 'holding_id': holding_id, 'create_holding': create_holding}, None


@app.route('/import/mintos/preview', methods=['POST'])
@login_required
def mintos_import_preview():
    db = get_db()
    upload = request.files.get('new_file')
    if upload and upload.filename:
        filename = secure_filename(upload.filename)
        if not filename.lower().endswith(MINTOS_EXTENSIONS):
            flash(f"Only {' / '.join(MINTOS_EXTENSIONS)} files can be added here.", 'danger')
            return redirect(url_for('import_page'))
        try:
            filename = store_checked_upload(upload, MINTOS_FOLDER, filename, parse_mintos_xlsx)
        except ValueError as exc:
            flash(str(exc), 'danger')
            return redirect(url_for('import_page'))
        flash(f'Added {filename} to the Mintos folder.', 'info')

    settings, error = parse_mintos_import_settings(db, current_user.id)
    if error:
        flash(error, 'danger')
        return redirect(url_for('import_page'))

    try:
        plan = build_mintos_import_plan(
            db, current_user.id, settings['account_id'], settings['holding_id'], settings['create_holding']
        )
    except ValueError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('import_page'))

    return render_import_page(mintos_preview=(settings, plan))


@app.route('/import/mintos/confirm', methods=['POST'])
@login_required
def mintos_import_confirm():
    db = get_db()
    try:
        settings = json.loads(request.form.get('settings_json') or '{}')
        if not isinstance(settings, dict):
            raise ValueError
    except ValueError:
        flash('Invalid import settings.', 'danger')
        return redirect(url_for('import_page'))

    try:
        message = run_mintos_import(db, current_user.id, settings)
    except ValueError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('import_page'))

    flash(message, 'success')
    return redirect(url_for('investments'))


def run_mintos_import(db, user_id, settings):
    """Import the Mintos statements with confirmed/saved settings and commit.
    Shared by the confirm step and the Sync page. Returns a summary message;
    raises ValueError with a user-facing message."""
    account_id = settings.get('account_id')
    valid_account_ids = {acc['id'] for acc in get_investment_accounts(db, user_id)}
    if account_id not in valid_account_ids:
        raise ValueError('Invalid investment account selected.')

    holding = None
    holding_id = settings.get('holding_id')
    if holding_id:
        holding = db.execute(
            '''SELECT * FROM investment_holdings
               WHERE id = ? AND user_id = ? AND account_id = ? AND asset_class = 'Mintos Lending' ''',
            (holding_id, user_id, account_id),
        ).fetchone()
    if not holding:
        holding = find_or_create_mintos_holding(
            db, user_id, account_id, create_if_missing=bool(settings.get('create_holding'))
        )
    if not holding:
        raise ValueError('No Mintos Lending holding in that account. Enable "create holding" or pick one.')

    plan = build_mintos_import_plan(
        db, user_id, account_id, holding['id'], bool(settings.get('create_holding'))
    )
    result = import_mintos_statement(db, user_id, holding, plan)
    set_user_setting(db, user_id, 'mintos_import', {
        'account_id': account_id,
        'holding_id': holding['id'],
        'create_holding': bool(settings.get('create_holding')),
    })
    record_files_imported(db, user_id, 'mintos')
    db.commit()
    return (
        f"Mintos: added {result['deposits_created']} deposit(s) and {result['withdrawals_created']} withdrawal(s); "
        f"value {result['valuation_action']} at {format_currency(plan['current_total_value'], plan['currency'])}."
    )


# ---------------------------------------------------------------------------
# Sync page: one-click fetching per source (connectors in sync_connectors.py).
# Each connector writes a CSV into data/raw/<source>/ in the format the
# source's parser reads, then the normal bank import runs with the settings
# saved by the last manual import (so the first import of a source is always
# done on /import/bank, where the accounts are mapped).
# ---------------------------------------------------------------------------

SYNC_FETCH_OVERLAP_DAYS = 31
# Trade Republic: refuse to auto-import when pytr ids don't match the ids
# already imported from the official CSV export for the overlapping period.
TR_MIN_ID_MATCH_RATE = 0.8


def latest_imported_date(db, user_id, id_prefix):
    row = db.execute(
        r'''SELECT MAX(date) AS last_date FROM transactions
            WHERE user_id = ? AND id_transaction LIKE ? ESCAPE '\' ''',
        (user_id, id_prefix.replace('_', r'\_') + r'\_%'),
    ).fetchone()
    return datetime.strptime(row['last_date'][:10], '%Y-%m-%d').date() if row and row['last_date'] else None


def sync_fetch_start(db, user_id, id_prefix, default_days):
    """First date to fetch: a month before the newest imported row, so late
    bookings are picked up; `default_days` back when nothing is imported yet."""
    last_date = latest_imported_date(db, user_id, id_prefix)
    if last_date:
        return last_date - timedelta(days=SYNC_FETCH_OVERLAP_DAYS)
    return datetime.now().date() - timedelta(days=default_days)


def save_sync_file(source, csv_text, suffix):
    folder = BANK_IMPORT_SOURCES[source]['folder']
    os.makedirs(folder, exist_ok=True)
    filename = f"{datetime.now().strftime('%Y_%m_%d_%H%M%S')}_{suffix}.csv"
    with open(os.path.join(folder, filename), 'w', encoding='utf-8', newline='') as handle:
        handle.write(csv_text)
    return filename


def import_synced_source(db, user_id, source, filename, extra=None):
    """Run the bank import for a freshly synced source with its saved settings.
    Returns [(message, category)] and records the run under sync.<source>."""
    label = BANK_IMPORT_SOURCES[source]['label']
    status = {'ran_at': datetime.now().isoformat(timespec='seconds'), 'file': filename, **(extra or {})}
    settings = get_user_setting(db, user_id, f'bank_import.{source}', None)
    error = validate_bank_import_settings(db, user_id, source, settings) if settings else 'not set up'
    if error:
        status['result'] = 'needs_setup'
        set_user_setting(db, user_id, f'sync.{source}', status)
        db.commit()
        return [(
            f'{label}: fetched {filename}. Map its accounts once on the Import page and confirm; '
            'later syncs import automatically.',
            'warning',
        )]
    try:
        result = run_bank_import(db, user_id, source, settings)
    except ValueError as exc:
        db.rollback()  # or /sync/all's next step would commit a half-done import
        return [(f'{label}: {exc}', 'danger')]
    status.update({'result': 'imported', 'imported': result['imported'], 'updated': result['updated']})
    set_user_setting(db, user_id, f'sync.{source}', status)
    db.commit()
    return bank_import_result_messages(source, result)


# The dedicated browser profile of the Revolut login window (next to the secret
# key, gitignored). Its cookies are cleared after every sync.
REVOLUT_PROFILE_DIR = os.path.join(app.instance_path, 'revolut_browser')
REVOLUT_FIRST_FETCH_DAYS = 730


def revolut_browser_available():
    """Whether "Log in and sync" can open a window (Playwright is installed;
    the Docker image leaves it out)."""
    return importlib.util.find_spec('playwright') is not None


def revolut_pockets_on_file():
    """{pocket id: {'kind': 'fund'|'credit', 'currency', 'last_date'}} of the fund
    and credit card pockets in the Revolut files already fetched, so a pocket once
    synced is fetched again without anyone naming it."""
    pockets = {}
    folder = BANK_IMPORT_SOURCES['revolut']['folder']
    for name in list_bank_import_files('revolut'):
        try:
            parsed = parse_bank_file('revolut', os.path.join(folder, name))
        except Exception:
            continue  # the import reports an unreadable file
        for pocket_id, found in (parsed.get('pockets') or {}).items():
            known = pockets.setdefault(pocket_id, dict(found))
            if found.get('last_date', '') > known.get('last_date', ''):
                known['last_date'] = found['last_date']
    return pockets


def revolut_pocket_label(pocket):
    kind, currency = pocket.get('kind'), pocket.get('currency') or ''
    if kind == 'credit':
        return 'credit card'
    if kind == 'fund':
        return f'{currency} fund'.strip()
    return f'{currency} pocket'.strip()


# The pockets fetched on their own: a money-market fund's (the wallet feed leaves
# out the USD/GBP ones, and every fund's daily returns), the credit card's (the
# wallet feed only has its repayments) and one whose own request was pasted. Never
# an ordinary vault or the current account: the wallet feed brings those, and their
# own feeds reach back to moves the app holds in another form.
REVOLUT_POCKET_KINDS = ('fund', 'credit', 'pasted')


def revolut_sync_pockets(saved, on_file, wallet, pasted):
    """{pocket id: {'kind', 'currency', 'synced', 'last_date', 'from'}}: the pockets
    to fetch on their own, from every place that names one. `from` is where the id
    came from (the first of: saved by an earlier sync, the files, the wallet
    endpoint, the pasted cURL)."""
    pockets = {}

    def add(pocket_id, origin, **details):
        if not pocket_id or details.get('kind') not in REVOLUT_POCKET_KINDS:
            return
        pocket = pockets.setdefault(str(pocket_id), {'from': origin})
        for key, value in details.items():
            if value and not pocket.get(key):
                pocket[key] = value

    for pocket_id, details in (saved or {}).items():
        add(pocket_id, 'saved', **{key: details.get(key) for key in ('kind', 'currency', 'synced')})
    for pocket_id, details in on_file.items():
        add(pocket_id, 'files', **details)
    for pocket in (wallet or {}).get('pockets', []):
        add(pocket['id'], 'wallet', kind={'CREDIT': 'credit', 'SAVINGS_EXTERNAL': 'fund'}.get(pocket['type']),
            currency=pocket['currency'])
    add(pasted, 'curl', kind='pasted')
    return pockets


def revolut_scope_start(synced, fallback):
    """First date to fetch for a wallet or pocket last fetched on `synced`."""
    try:
        return datetime.strptime(synced or '', '%Y-%m-%d').date() - timedelta(days=SYNC_FETCH_OVERLAP_DAYS)
    except ValueError:
        return fallback


def sync_revolut_session(db, user_id, revolut_session, wallet, paths=None):
    """Fetch everything one Revolut session reads and import it: the wallet, plus
    every pocket that is fetched on its own (REVOLUT_POCKET_KINDS: the fund pockets
    and the credit card), into one file. `wallet` is fetch_revolut_wallet's
    answer (None when it gave none). What was fetched and until when is kept in
    revolut.scopes (ids and dates only), so the next sync asks for a month, and a
    pocket seen once is fetched every time."""
    scopes = get_user_setting(db, user_id, 'revolut.scopes', None) or {}
    today = datetime.now().date()
    first_fetch = today - timedelta(days=REVOLUT_FIRST_FETCH_DAYS)
    wallet_id = revolut_session['wallet_id'] or (wallet or {}).get('wallet_id') or scopes.get('wallet_id') or ''
    pockets = revolut_sync_pockets(
        scopes.get('pockets'), revolut_pockets_on_file(), wallet, revolut_session['pocket_id'])

    by_leg = {}
    fetched_scopes = []
    warnings = []

    def fetch(label, wallet_id='', pocket_id='', since=None):
        rows = sync_connectors.fetch_revolut_transactions(
            {**revolut_session, 'wallet_id': wallet_id, 'pocket_id': pocket_id}, since)
        for transaction in rows:
            leg_id = transaction.get('legId') or transaction.get('id')
            if leg_id:
                by_leg[leg_id] = transaction
        fetched_scopes.append({'label': label, 'rows': len(rows)})
        return rows

    if wallet_id:
        fetch('wallet', wallet_id=wallet_id, since=revolut_scope_start(
            scopes.get('wallet_synced'), sync_fetch_start(db, user_id, 'rev', REVOLUT_FIRST_FETCH_DAYS)))

    card_types = defaultdict(int)
    saved_pockets = {}
    for pocket_id, pocket in sorted(pockets.items()):
        if pocket.get('synced'):
            saved_pockets[pocket_id] = {key: pocket[key] for key in ('kind', 'currency', 'synced') if pocket.get(key)}
        # A fund pocket on file continues from its newest day there; the card's
        # rows on file are only the repayments the wallet feed shows.
        on_file_start = revolut_scope_start(pocket.get('last_date') if pocket.get('kind') == 'fund' else '', first_fetch)
        try:
            rows = fetch(revolut_pocket_label(pocket), pocket_id=pocket_id,
                         since=revolut_scope_start(pocket.get('synced'), on_file_start))
        except SyncError as exc:
            if exc.action == 'login':
                raise
            warnings.append((f'Revolut: the {revolut_pocket_label(pocket)} was not fetched ({exc})', 'warning'))
            continue
        for row in rows:
            account = row.get('account') or {}
            if account.get('id') != pocket_id:
                continue
            account_type = str(account.get('type') or '').upper()
            if account_type == 'CREDIT':
                pocket['kind'] = 'credit'
                card_types[str(row.get('type') or '?')] += 1
            elif account_type == 'SAVINGS_EXTERNAL':
                pocket['kind'] = 'fund'
            pocket['currency'] = pocket.get('currency') or str(row.get('currency') or '').upper()
        fetched_scopes[-1]['label'] = revolut_pocket_label(pocket)
        saved_pockets[pocket_id] = {
            'synced': today.isoformat(),
            **{key: pocket[key] for key in ('kind', 'currency') if pocket.get(key)},
        }

    if not fetched_scopes:
        raise SyncError('Revolut did not name a wallet or a pocket to fetch. Click "See all" under the '
                        'transactions in the Revolut window, or paste a cURL of that request.')
    transactions = list(by_leg.values())
    # Custom categories come as ids: Revolut's own names fill in the ones not
    # named by hand on the Sync page (those win).
    custom_categories = get_user_setting(db, user_id, 'revolut.custom_categories', {}) or {}
    newly_named = {
        category_id: name
        for category_id, name in sync_connectors.fetch_revolut_custom_categories(revolut_session).items()
        if category_id not in custom_categories
    }
    custom_categories = {**custom_categories, **newly_named}
    csv_text, unknown = sync_connectors.revolut_transactions_to_csv(transactions, custom_categories)
    filename = save_sync_file('revolut', csv_text, 'sync')
    if newly_named:
        set_user_setting(db, user_id, 'revolut.custom_categories', custom_categories)
    # The file is on disk and every import reads it, so the next sync can start
    # from today whether or not this import goes through.
    set_user_setting(db, user_id, 'revolut.scopes', {
        'wallet_id': wallet_id,
        'wallet_synced': today.isoformat() if wallet_id else scopes.get('wallet_synced'),
        'pockets': saved_pockets,
    })
    origins = defaultdict(int)
    for pocket in pockets.values():
        origins[pocket['from']] += 1
    found = {
        'fetched': len(transactions),
        'scopes': fetched_scopes,
        'pocket_ids_from': dict(origins),
        'wallet_endpoint': bool(wallet),
        'card_types': dict(card_types),
        'categories_named': len(newly_named),
        # What Revolut says each pocket holds now (minor units), by type and currency.
        'pocket_balances': [
            {'type': pocket['type'], 'currency': pocket['currency'], 'balance': pocket['balance']}
            for pocket in (wallet or {}).get('pockets', []) if isinstance(pocket.get('balance'), (int, float))
        ],
    }
    if paths is not None:
        found['paths'] = list(paths)
    messages = import_synced_source(db, user_id, 'revolut', filename, found)
    pocket_labels = [scope['label'] for scope in fetched_scopes if scope['label'] != 'wallet']
    if pocket_labels:
        messages.insert(0, (
            f"Revolut: fetched {'the wallet and ' if wallet_id else ''}{len(pocket_labels)} "
            f"pocket{'' if len(pocket_labels) == 1 else 's'} on {'their' if len(pocket_labels) > 1 else 'its'} own "
            f"({', '.join(pocket_labels)}).",
            'info',
        ))
    if card_types and not (get_user_setting(db, user_id, 'bank_import.revolut', None) or {}).get('credit_account_id'):
        messages.append((
            f'Revolut credit card: {sum(card_types.values())} rows fetched but not booked. Pick a credit card '
            'account for them on the Import page to book its purchases as spending.',
            'info',
        ))
    if newly_named:
        messages.append((
            f"Revolut: named {len(newly_named)} custom categor{'y' if len(newly_named) == 1 else 'ies'} "
            f"from Revolut ({', '.join(sorted(newly_named.values()))}).",
            'info',
        ))
    messages += warnings
    if unknown:
        messages.append((
            f"Revolut: {len(unknown)} custom categor{'y' if len(unknown) == 1 else 'ies'} without a name "
            f"(imported uncategorised): {', '.join(unknown)}. Name them under Revolut custom categories.",
            'warning',
        ))
    return messages


def sync_revolut(db, user_id, curl_text):
    """Sync Revolut with the session of a pasted cURL."""
    revolut_session = sync_connectors.parse_revolut_curl(curl_text)
    return sync_revolut_session(db, user_id, revolut_session, sync_connectors.fetch_revolut_wallet(revolut_session))


def sync_revolut_browser(db, user_id):
    """Sync Revolut with the session of a login in the window this opens. Blocks
    until the user has logged in (or REVOLUT_LOGIN_TIMEOUT)."""
    scopes = get_user_setting(db, user_id, 'revolut.scopes', None) or {}
    captured = sync_connectors.capture_revolut_session(REVOLUT_PROFILE_DIR, scopes.get('wallet_id') or '')
    return sync_revolut_session(db, user_id, captured['session'], captured['wallet'], captured['paths'])


def run_revolut_sync_step(db, user_id, step):
    """run_sync_step for a Revolut sync, whose messages are also kept
    (sync.revolut_outcome) and shown on the Sync page: the login window keeps the
    request open for minutes, and a page left meanwhile never shows its flashes."""
    messages = run_sync_step('Revolut', step)
    set_user_setting(db, user_id, 'sync.revolut_outcome', {
        'at': datetime.now().isoformat(timespec='seconds'),
        'messages': [[message, category] for message, category in messages],
    })
    db.commit()
    return messages


def check_trade_republic_ids(db, user_id, csv_text):
    """Error message when pytr ids don't line up with already imported TR
    rows in the overlapping period (would create duplicates), else None."""
    settings = get_user_setting(db, user_id, 'bank_import.trade_republic', {}) or {}
    from_date = settings.get('from_date') or ''
    last_date = latest_imported_date(db, user_id, 'tr')
    if not last_date:
        return None
    overlap_ids = [
        row['id_transaction'] for row in parse_trade_republic_csv(csv_text)['rows']
        if row['date'] <= last_date.isoformat() and row['date'] >= from_date
        # Withholding-tax rows are derived, and may be new for rows imported earlier.
        and not row['id_transaction'].endswith('_tax')
    ]
    if len(overlap_ids) < 5:
        return None
    placeholders = ','.join('?' for _ in overlap_ids)
    matched = db.execute(
        f'SELECT COUNT(DISTINCT id_transaction) FROM transactions WHERE user_id = ? AND id_transaction IN ({placeholders})',
        (user_id, *overlap_ids),
    ).fetchone()[0]
    if matched / len(overlap_ids) >= TR_MIN_ID_MATCH_RATE:
        return None
    return (
        f'Trade Republic: only {matched} of {len(overlap_ids)} fetched rows up to {last_date} match '
        'already imported ids, so importing would duplicate them. Nothing imported. On the Import page, set '
        f'Trade Republic "Only import from date" to {last_date + timedelta(days=1)} and sync again.'
    )


def sync_trade_republic(db, user_id):
    since = sync_fetch_start(db, user_id, 'tr', 3650)
    folder = BANK_IMPORT_SOURCES['trade_republic']['folder']
    cache_dir = pathlib.Path(folder) / 'pytr_cache'
    events = sync_connectors.fetch_trade_republic_events(since, cache_dir)
    csv_text, skipped = sync_connectors.trade_republic_events_to_csv(events)
    guard_error = check_trade_republic_ids(db, user_id, csv_text)
    if guard_error:
        # Kept outside the scanned folder for inspection.
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / f"{datetime.now().strftime('%Y_%m_%d_%H%M%S')}_unverified.csv").write_text(csv_text, encoding='utf-8')
        return [(guard_error, 'danger')]
    filename = save_sync_file('trade_republic', csv_text, 'pytr')
    messages = import_synced_source(db, user_id, 'trade_republic', filename, {'fetched': len(events)})
    if skipped:
        details = ', '.join(f'{count} {reason}' for reason, count in sorted(skipped.items()))
        moves_cash = any(reason.startswith(sync_connectors.TR_UNMAPPED_CASH_SKIP) for reason in skipped)
        messages.append((f'Trade Republic: skipped events: {details}.', 'warning' if moves_cash else 'info'))
    try:
        positions = sync_connectors.fetch_trade_republic_portfolio()
        messages += apply_trade_republic_portfolio(db, user_id, positions)
    except Exception as exc:
        # The import above is already committed (keep its messages); prices just
        # stay as they were. Anything but a SyncError is shown by type only.
        db.rollback()
        messages.append((sync_error_message('Trade Republic: prices not updated', exc), 'warning'))
    return messages


def apply_trade_republic_portfolio(db, user_id, positions):
    """Set the TR investment account's holdings to the prices TR quotes, and warn
    where the imported quantity differs from TR's (a missed event). Private-equity
    funds take TR's quantity instead: TR already counts the units of savings-plan
    orders that are paid but not settled, which the timeline only reports later."""
    settings = get_user_setting(db, user_id, 'bank_import.trade_republic', {}) or {}
    account_id = settings.get('investment_account_id') if settings.get('create_investments') else None
    if not account_id:
        return []
    holdings = {}
    unkeyed = {}  # funds a switch created by name, without an ISIN
    for row in db.execute(
        "SELECT * FROM investment_holdings WHERE user_id = ? AND account_id = ? AND asset_class != 'Cash'",
        (user_id, int(account_id)),
    ).fetchall():
        if normalize_isin(row['isin']):
            holdings[normalize_isin(row['isin'])] = row
        else:
            unkeyed.setdefault((row['asset_name'] or '').strip().lower(), row)
    updated = 0
    adopted = 0
    mismatches = []
    for position in positions:
        holding = holdings.get(normalize_isin(position['isin']))
        if not holding and (holding := unkeyed.pop(position['name'].strip().lower(), None)):
            db.execute('UPDATE investment_holdings SET isin = ? WHERE id = ? AND user_id = ?',
                       (normalize_isin(position['isin']), holding['id'], user_id))
        if not holding:
            mismatches.append(f"{position['name']} (not imported, TR has {position['quantity']:f})")
            continue
        if holding['asset_class'] not in VALUATION_TRACKED_CLASSES and position['price'] > 0:
            db.execute(
                '''UPDATE investment_holdings SET current_price = ?, updated_at = CURRENT_TIMESTAMP
                   WHERE id = ? AND user_id = ?''',
                (float(position['price'].quantize(DECIMAL_MONEY_PLACES)), holding['id'], user_id),
            )
            updated += 1
        quantity = Decimal(str(holding['quantity'] or 0)).quantize(DECIMAL_QUANTITY_PLACES)
        if abs(quantity - position['quantity']) <= Decimal('0.0001'):
            continue
        if holding['asset_class'] == 'Private Equity Fund':
            # The average cost stays: the extra units were bought at about the same price.
            db.execute(
                '''UPDATE investment_holdings SET quantity = ?, updated_at = CURRENT_TIMESTAMP
                   WHERE id = ? AND user_id = ?''',
                (float(position['quantity'].quantize(DECIMAL_QUANTITY_PLACES)), holding['id'], user_id),
            )
            adopted += 1
            continue
        mismatches.append(f"{holding['asset_name']} (app {quantity.normalize():f}, TR {position['quantity']:f})")
    db.commit()
    messages = [(f'Trade Republic: updated the price of {updated} holdings.', 'success')] if updated else []
    if adopted:
        messages.append((f'Trade Republic: took the quantity of {adopted} private-equity holdings from TR.', 'info'))
    if mismatches:
        messages.append((
            'Trade Republic: quantities differ from your TR portfolio: ' + '; '.join(mismatches) + '.',
            'warning',
        ))
    return messages


def enable_banking_client():
    return sync_connectors.EnableBankingClient(
        os.environ.get('ENABLE_BANKING_APP_ID', ''),
        os.environ.get('ENABLE_BANKING_KEY_PATH', ''),
    )


def enable_banking_redirect_url():
    return os.environ.get('ENABLE_BANKING_REDIRECT_URL') or url_for('sync_callback', _external=True)


def sync_open_banking(db, user_id, source):
    config = BANK_IMPORT_SOURCES[source]
    label = config['label']
    consent = get_user_setting(db, user_id, f'enable_banking.{source}', None)
    if not consent or not consent.get('accounts'):
        return [(f'{label}: connect the bank first.', 'warning')]
    client = enable_banking_client()
    since = sync_fetch_start(db, user_id, config['open_banking']['id_prefix'], 730)
    rows = []
    balances = []
    for account in consent['accounts']:
        try:
            transactions = client.fetch_transactions(account['uid'], since)
        except SyncError as exc:
            if exc.action == 'reconnect' or latest_imported_date(db, user_id, config['open_banking']['id_prefix']):
                raise
            # First fetch: many banks only serve ~90 days without a fresh SCA.
            transactions = client.fetch_transactions(account['uid'], datetime.now().date() - timedelta(days=89))
        rows.extend(sync_connectors.open_banking_transactions_to_rows(account, transactions))
        balance = client.fetch_balance(account['uid'])
        account_key = sync_connectors.open_banking_account_key(account)
        if config['open_banking'].get('key_by_currency'):
            account_key = open_banking_currency_key(account_key, account['currency'])
        balances.append({
            'account_key': account_key,
            'amount': balance.get('amount'),
            'currency': balance.get('currency') or account['currency'],
        })
    csv_text = sync_connectors.rows_to_csv_text(sync_connectors.OPEN_BANKING_CSV_FIELDS, rows)
    filename = save_sync_file(source, csv_text, 'api')
    return import_synced_source(db, user_id, source, filename, {'fetched': len(rows), 'balances': balances})


def consent_days_left(consent):
    try:
        valid_until = datetime.fromisoformat(str(consent.get('valid_until')).replace('Z', '+00:00'))
    except ValueError:
        return None
    if valid_until.tzinfo:
        valid_until = valid_until.astimezone().replace(tzinfo=None)
    return (valid_until - datetime.now()).days


SYNC_ID_PREFIXES = {
    'revolut': 'rev',
    'trade_republic': 'tr',
    'edenred_restaurant': 'edr',
    'edenred_mobility': 'edr',
}


def build_sync_context(db, user_id):
    sources = []
    upload_by_folder = {}
    for source, config in BANK_IMPORT_SOURCES.items():
        if config.get('archived'):
            continue
        if source in ('revolut', 'trade_republic'):
            kind = source
        elif config.get('open_banking'):
            kind = 'open_banking'
        else:
            kind = 'upload'
        has_settings = bool(get_user_setting(db, user_id, f'bank_import.{source}', None))
        if kind == 'upload' and config['folder'] in upload_by_folder:
            # One upload card per folder (Edenred restaurant + mobility).
            shared = upload_by_folder[config['folder']]
            shared['label'] += f" / {config['label']}"
            shared['has_settings'] = shared['has_settings'] or has_settings
            continue
        id_prefix = SYNC_ID_PREFIXES.get(source) or (config.get('open_banking') or {}).get('id_prefix')
        entry = {
            'key': source,
            'label': config['label'],
            'kind': kind,
            'extensions': config['extensions'],
            'has_settings': has_settings,
            'last_sync': get_user_setting(db, user_id, f'sync.{source}', None),
            'last_imported': latest_imported_date(db, user_id, id_prefix) if id_prefix else None,
        }
        if kind == 'upload':
            upload_by_folder[config['folder']] = entry
        if kind == 'open_banking':
            consent = get_user_setting(db, user_id, f'enable_banking.{source}', None)
            entry['consent'] = consent
            entry['days_left'] = consent_days_left(consent) if consent else None
            settings = get_user_setting(db, user_id, f'bank_import.{source}', {}) or {}
            balance_checks = []
            for balance in (entry['last_sync'] or {}).get('balances', []):
                account_id = (settings.get('currency_accounts') or {}).get(str(balance['account_key']).upper())
                app_balance = get_account_current_balance(db, user_id, account_id) if account_id else None
                balance_checks.append({**balance, 'app_balance': app_balance})
            entry['balance_checks'] = balance_checks
        sources.append(entry)
    revolut_categories = get_user_setting(db, user_id, 'revolut.custom_categories', {}) or {}
    mintos = {
        'has_settings': bool(get_user_setting(db, user_id, 'mintos_import', None)),
        'files': list_mintos_files(),
    }
    return sources, revolut_categories, mintos


@app.route('/sync')
@login_required
def sync_page():
    db = get_db()
    sources, revolut_categories, mintos = build_sync_context(db, current_user.id)
    return render_template(
        'sync.html',
        sources=sources,
        revolut_categories=revolut_categories,
        mintos=mintos,
        auto_sync=get_user_setting(db, current_user.id, 'sync.auto', None) or {},
        revolut_browser_available=revolut_browser_available(),
        revolut_outcome=get_user_setting(db, current_user.id, 'sync.revolut_outcome', None),
        enable_banking_configured=bool(
            os.environ.get('ENABLE_BANKING_APP_ID') and os.environ.get('ENABLE_BANKING_KEY_PATH')
        ),
    )


def flash_sync_messages(messages):
    for message, category in messages:
        flash(message, category)


def sync_error_message(label, exc):
    """Flash text for a failed sync step. A SyncError is written for the user;
    anything else shows (and logs) only its type and where it was raised: its
    text, and the debugger's frame variables, can hold the pasted Revolut cURL,
    a bank token or the Enable Banking key."""
    if isinstance(exc, SyncError):
        return f'{label}: {exc}'
    frames = traceback.extract_tb(exc.__traceback__)
    where = f'{frames[-1].filename}:{frames[-1].lineno}' if frames else '?'
    app.logger.error('%s failed: %s at %s', label, type(exc).__name__, where)
    return f'{label}: unexpected error ({type(exc).__name__}).'


def run_sync_step(label, step):
    """Run one connector, turning any failure into a flash-able message. Each
    step commits its own work, so a failed step's leftovers are rolled back
    rather than committed by the next step of /sync/all."""
    try:
        return step()
    except Exception as exc:
        get_db().rollback()
        return [(sync_error_message(label, exc), 'danger')]


@app.route('/sync/revolut', methods=['POST'])
@login_required
def sync_revolut_route():
    db = get_db()
    curl_text = request.form.get('curl', '')
    if not curl_text.strip():
        flash('Paste the cURL of the Revolut transactions/last request first.', 'warning')
        return redirect(url_for('sync_page'))
    flash_sync_messages(run_revolut_sync_step(db, current_user.id, lambda: sync_revolut(db, current_user.id, curl_text)))
    return redirect(url_for('sync_page'))


@app.route('/sync/revolut/browser', methods=['POST'])
@login_required
def sync_revolut_browser_route():
    """Open the Revolut login window and sync once logged in. The request waits
    for the login, so the Sync page stays loading meanwhile."""
    db = get_db()
    if not revolut_browser_available():
        flash('The Revolut login window is not available here. Paste a cURL instead.', 'warning')
        return redirect(url_for('sync_page'))
    flash_sync_messages(run_revolut_sync_step(db, current_user.id, lambda: sync_revolut_browser(db, current_user.id)))
    return redirect(url_for('sync_page'))


@app.route('/sync/revolut/categories', methods=['POST'])
@login_required
def sync_revolut_categories():
    db = get_db()
    text = request.form.get('categories', '')
    if '[custom.categories]' not in text.lower():
        text = '[custom.categories]\n' + text
    mapping = sync_connectors.parse_revolver_custom_categories(text)
    set_user_setting(db, current_user.id, 'revolut.custom_categories', mapping)
    db.commit()
    flash(f'Saved {len(mapping)} Revolut custom categories.', 'success')
    return redirect(url_for('sync_page'))


@app.route('/sync/trade_republic', methods=['POST'])
@login_required
def sync_trade_republic_route():
    db = get_db()
    flash_sync_messages(run_sync_step('Trade Republic', lambda: sync_trade_republic(db, current_user.id)))
    return redirect(url_for('sync_page'))


@app.route('/sync/trade_republic/login', methods=['POST'])
@login_required
def sync_trade_republic_login():
    try:
        outcome = sync_connectors.trade_republic_login()
    except Exception as exc:
        flash(sync_error_message('Trade Republic', exc), 'danger')
        return redirect(url_for('sync_page'))
    flash(
        'Trade Republic: session is still valid.' if outcome == 'already'
        else 'Trade Republic: login confirmed. You can sync now.',
        'success',
    )
    return redirect(url_for('sync_page'))


@app.route('/sync/bank/<source>/connect', methods=['POST'])
@login_required
def sync_bank_connect(source):
    config = BANK_IMPORT_SOURCES.get(source)
    if not config or not config.get('open_banking'):
        flash('Unknown bank.', 'danger')
        return redirect(url_for('sync_page'))
    try:
        client = enable_banking_client()
        aspsp = client.find_aspsp(config['open_banking']['aspsp'], config['open_banking']['country'])
        state = sync_connectors.new_oauth_state()
        auth_url = client.start_authorization(aspsp, enable_banking_redirect_url(), state)
    except Exception as exc:
        flash(sync_error_message(config['label'], exc), 'danger')
        return redirect(url_for('sync_page'))
    if urlsplit(auth_url or '').scheme != 'https':
        flash(f"{config['label']}: Enable Banking returned an unexpected login address.", 'danger')
        return redirect(url_for('sync_page'))
    session['enable_banking_state'] = {'state': state, 'source': source}
    # A page that forwards instead of a 302: the CSP's form-action 'self' would
    # block a form POST that redirects to the bank.
    return render_template('sync_redirect.html', auth_url=auth_url, label=config['label'])


def complete_bank_connection(code, state):
    # Compare before dropping the pending state: a forged link must not cancel it.
    pending = session.get('enable_banking_state') or {}
    expected = pending.get('state') or ''
    if not expected or not state or not hmac.compare_digest(state.encode(), expected.encode()):
        flash('Bank connection expired or did not start here. Click Connect again.', 'danger')
        return redirect(url_for('sync_page'))
    session.pop('enable_banking_state', None)
    source = pending['source']
    label = BANK_IMPORT_SOURCES[source]['label']
    try:
        consent = enable_banking_client().create_session(code)
    except Exception as exc:
        flash(sync_error_message(label, exc), 'danger')
        return redirect(url_for('sync_page'))
    if not consent.get('accounts'):
        # Not kept: a consent without accounts has nothing to sync.
        flash(
            f'{label}: the bank shared no accounts. In restricted mode Enable Banking only returns '
            'the accounts linked to your application in its Control Panel: link them there, then '
            'click Connect again (and pick every account if the bank asks).',
            'warning',
        )
        return redirect(url_for('sync_page'))
    db = get_db()
    set_user_setting(db, current_user.id, f'enable_banking.{source}', consent)
    db.commit()
    flash(
        f"{label}: connected {len(consent['accounts'])} account(s), consent valid until "
        f"{str(consent.get('valid_until') or '?')[:10]}.",
        'success',
    )
    return redirect(url_for('sync_page'))


@app.route('/sync/callback')
@login_required
def sync_callback():
    if request.args.get('error'):
        # Only the bank, which knows the state, may cancel a pending connection;
        # a link from anywhere else must not drop it or put its text on the page.
        pending = session.get('enable_banking_state') or {}
        state = request.args.get('state') or ''
        if not pending.get('state') or not hmac.compare_digest(state.encode(), pending['state'].encode()):
            flash('Ignored a bank callback that did not start here.', 'warning')
            return redirect(url_for('sync_page'))
        session.pop('enable_banking_state', None)
        reason = (request.args.get('error_description') or request.args['error'])[:200]
        flash(f'Bank connection cancelled: {reason}', 'warning')
        return redirect(url_for('sync_page'))
    return complete_bank_connection(request.args.get('code'), request.args.get('state'))


@app.route('/sync/callback/manual', methods=['POST'])
@login_required
def sync_callback_manual():
    # For a redirect URL that isn't this app: paste the address the bank
    # sent the browser to (it carries ?code=...&state=...).
    query = parse_qs(urlsplit(request.form.get('redirected_url', '').strip()).query)
    return complete_bank_connection((query.get('code') or [''])[0], (query.get('state') or [''])[0])


@app.route('/sync/bank/<source>', methods=['POST'])
@login_required
def sync_bank_route(source):
    config = BANK_IMPORT_SOURCES.get(source)
    if not config or not config.get('open_banking'):
        flash('Unknown bank.', 'danger')
        return redirect(url_for('sync_page'))
    db = get_db()
    flash_sync_messages(run_sync_step(config['label'], lambda: sync_open_banking(db, current_user.id, source)))
    return redirect(url_for('sync_page'))


@app.route('/sync/upload/<source>', methods=['POST'])
@login_required
def sync_upload(source):
    """Manual sources (Edenred, Mintos): save the uploaded export and import it
    straight away with the saved settings."""
    db = get_db()
    upload = request.files.get('file')
    if not upload or not upload.filename:
        flash('Choose a file to upload.', 'warning')
        return redirect(url_for('sync_page'))
    filename = secure_filename(upload.filename)

    if source == 'mintos':
        if not filename.lower().endswith(MINTOS_EXTENSIONS):
            flash('Mintos statements must be .xlsx files.', 'danger')
            return redirect(url_for('sync_page'))
        try:
            filename = store_checked_upload(upload, MINTOS_FOLDER, filename, parse_mintos_xlsx)
        except ValueError as exc:
            flash(f'Mintos: {exc}', 'danger')
            return redirect(url_for('sync_page'))
        settings = get_user_setting(db, current_user.id, 'mintos_import', None)
        if not settings:
            flash(f'Saved {filename}. Import it once in Mintos below to choose the holding.', 'warning')
            return redirect(url_for('import_page'))
        try:
            flash(run_mintos_import(db, current_user.id, settings), 'success')
        except ValueError as exc:
            db.rollback()
            flash(f'Mintos: {exc}', 'danger')
        except Exception as exc:
            db.rollback()
            flash(sync_error_message('Mintos', exc), 'danger')
        return redirect(url_for('sync_page'))

    config = BANK_IMPORT_SOURCES.get(source)
    if not config or config.get('archived') or source in ('revolut', 'trade_republic') or config.get('open_banking'):
        flash('Unknown upload source.', 'danger')
        return redirect(url_for('sync_page'))
    if not filename.lower().endswith(config['extensions']):
        flash(f"Only {' / '.join(config['extensions'])} files can be added here.", 'danger')
        return redirect(url_for('sync_page'))
    try:
        filename = store_checked_upload(
            upload, config['folder'], filename, bank_folder_file_check(config['folder']))
    except ValueError as exc:
        flash(f"{config['label']}: {exc}", 'danger')
        return redirect(url_for('sync_page'))
    # Sources sharing the folder (Edenred restaurant + mobility) pick their
    # own files by name: import the one(s) that read rows from this file.
    imported_any = False
    for key, other in BANK_IMPORT_SOURCES.items():
        if other['folder'] != config['folder']:
            continue
        try:
            files = load_bank_source_rows(key)['files']
        except ValueError as exc:
            flash(f"{other['label']}: {exc}", 'danger')
            continue
        if any(entry['name'] == filename and entry['row_count'] for entry in files):
            imported_any = True
            flash_sync_messages(run_sync_step(
                other['label'], lambda key=key: import_synced_source(db, current_user.id, key, filename)))
    if not imported_any:
        flash(f'Saved {filename}, but no rows were read from it. Check it on the Import page.', 'warning')
    return redirect(url_for('sync_page'))


@app.route('/sync/all', methods=['POST'])
@login_required
def sync_all():
    db = get_db()
    user_id = current_user.id
    messages = []
    curl_text = request.form.get('curl', '')
    if curl_text.strip():
        messages += run_revolut_sync_step(db, user_id, lambda: sync_revolut(db, user_id, curl_text))
    elif request.form.get('revolut_window') and revolut_browser_available():
        messages += run_revolut_sync_step(db, user_id, lambda: sync_revolut_browser(db, user_id))
    for source, label, step in unattended_sync_steps(db, user_id):
        messages += run_sync_step(label, step)
    if not messages:
        messages.append(('Nothing to sync yet: connect a source below first.', 'info'))
    flash_sync_messages(messages)
    return redirect(url_for('sync_page'))


def file_modified_at(path):
    """A file's modification time as a datetime, or None if it's gone."""
    try:
        return datetime.fromtimestamp(os.path.getmtime(path))
    except OSError:
        return None


def record_files_imported(db, user_id, source, at=None):
    """Note that a source's files were imported `at` (default now): files changed
    after it are imported on opening the app (folder_imports_pending). Never moves
    back, so a future-dated file isn't imported again and again."""
    at = at or datetime.now()
    last = get_user_setting(db, user_id, f'files_imported_at.{source}', None)
    if not last or datetime.fromisoformat(last) < at:
        set_user_setting(db, user_id, f'files_imported_at.{source}', at.isoformat())


def folder_import_sources(db, user_id):
    """{source: (label, folder, file names)} of the file importers imported once: the
    bank sources read from statement files dropped in data/raw/<source>/ (not
    archived, not a connector's), and Mintos."""
    sources = {
        source: (config['label'], config['folder'], list_bank_import_files(source))
        for source, config in BANK_IMPORT_SOURCES.items()
        if not config.get('archived') and not config.get('open_banking')
        and source not in ('revolut', 'trade_republic')
        and get_user_setting(db, user_id, f'bank_import.{source}', None)
    }
    if get_user_setting(db, user_id, 'mintos_import', None):
        sources['mintos'] = ('Mintos', MINTOS_FOLDER, list_mintos_files())
    return sources


def newest_folder_file(folder, names):
    """(modified at, name) of the most recently changed file, or None."""
    changed = [(file_modified_at(os.path.join(folder, name)), name) for name in names]
    return max((entry for entry in changed if entry[0]), default=None)


def folder_imports_pending(db, user_id):
    """[(source, label, newest file)] of the folder_import_sources with a file added
    or changed since their last import."""
    pending = []
    for source, (label, folder, names) in folder_import_sources(db, user_id).items():
        newest = newest_folder_file(folder, names)
        last = get_user_setting(db, user_id, f'files_imported_at.{source}', None)
        if newest and (not last or newest[0] > datetime.fromisoformat(last)):
            pending.append((source, label, newest[1]))
    return pending


def sync_import_folder(db, user_id, source, filename):
    """Import a file source's folder, with the saved settings, after a file came in.
    The attempt is recorded first, as of now or the newest file's time if that is
    later (a future-dated file): a file that fails is reported once, not retried on
    every page until the next file arrives."""
    _, folder, names = folder_import_sources(db, user_id)[source]
    newest = newest_folder_file(folder, names)
    record_files_imported(db, user_id, source, max(datetime.now(), newest[0]) if newest else None)
    db.commit()
    if source == 'mintos':
        try:
            return [(run_mintos_import(db, user_id, get_user_setting(db, user_id, 'mintos_import', None)), 'success')]
        except ValueError as exc:
            db.rollback()
            return [(f'Mintos: {exc}', 'danger')]
    return import_synced_source(db, user_id, source, filename)


def unattended_sync_steps(db, user_id):
    """[(source, label, step)] for what syncs with nobody there: Trade Republic
    once imported, every bank with an Enable Banking consent, and the file importers
    with new files in their folder (folder_imports_pending). (Revolut's wallet needs
    a login each time.)"""
    steps = []
    for source, label, filename in folder_imports_pending(db, user_id):
        steps.append((source, label, lambda source=source, filename=filename:
                      sync_import_folder(db, user_id, source, filename)))
    if get_user_setting(db, user_id, 'bank_import.trade_republic', None):
        steps.append(('trade_republic', 'Trade Republic', lambda: sync_trade_republic(db, user_id)))
    for source, config in BANK_IMPORT_SOURCES.items():
        consent = get_user_setting(db, user_id, f'enable_banking.{source}', None) if config.get('open_banking') else None
        if consent and consent.get('accounts'):
            steps.append((source, config['label'], lambda source=source: sync_open_banking(db, user_id, source)))
    return steps


# Opening the app syncs at most this often, and skips a source synced by hand
# within it: banks answer only ~4 unattended PSD2 requests a day.
AUTO_SYNC_INTERVAL = timedelta(hours=6)


def auto_sync_interval_over(settings):
    """Whether AUTO_SYNC_INTERVAL has passed since the last automatic sync."""
    last = settings.get('last_run')
    return not last or datetime.now() - datetime.fromisoformat(last) >= AUTO_SYNC_INTERVAL


def auto_sync_due(db, user_id):
    """Whether opening a page should start an automatic sync: the interval is over,
    or a file importer has new files (read from disk, so they needn't wait). Never
    in debug mode: the debugger can show a failing sync's frames, bank tokens included."""
    if app.debug:
        return False
    settings = get_user_setting(db, user_id, 'sync.auto', None) or {}
    if not settings.get('enabled', True):
        return False
    if folder_imports_pending(db, user_id):
        return True
    return bool(unattended_sync_steps(db, user_id)) and auto_sync_interval_over(settings)


def current_user_auto_sync_due():
    if not has_app_context() or not current_user.is_authenticated:
        return False
    return auto_sync_due(get_db(), current_user.id)


app.jinja_env.globals['auto_sync_due'] = current_user_auto_sync_due


@app.route('/sync/auto', methods=['POST'])
@login_required
def sync_auto():
    """Started by the page script when auto_sync_due: imports the file importers' new
    files and, once the interval is over, syncs the connectors not synced in the last
    AUTO_SYNC_INTERVAL. Answers their messages as JSON."""
    db = get_db()
    user_id = current_user.id
    if not auto_sync_due(db, user_id):
        return jsonify({'messages': []})
    settings = get_user_setting(db, user_id, 'sync.auto', None) or {}
    interval_over = auto_sync_interval_over(settings)
    if interval_over:
        # Claimed before the slow part, so a second tab doesn't start another run.
        set_user_setting(db, user_id, 'sync.auto', {**settings, 'last_run': datetime.now().isoformat(timespec='seconds')})
        db.commit()
    new_files = {source for source, _, _ in folder_imports_pending(db, user_id)}
    messages = []
    for source, label, step in unattended_sync_steps(db, user_id):
        if source not in new_files:
            last = (get_user_setting(db, user_id, f'sync.{source}', None) or {}).get('ran_at')
            if not interval_over or (last and datetime.now() - datetime.fromisoformat(last) < AUTO_SYNC_INTERVAL):
                continue
        messages += run_sync_step(label, step)
    return jsonify({'messages': [{'text': text, 'category': category} for text, category in messages]})


@app.route('/sync/auto/settings', methods=['POST'])
@login_required
def sync_auto_settings():
    db = get_db()
    settings = get_user_setting(db, current_user.id, 'sync.auto', None) or {}
    enabled = request.form.get('enabled') == 'on'
    set_user_setting(db, current_user.id, 'sync.auto', {**settings, 'enabled': enabled})
    db.commit()
    flash('Automatic sync is on.' if enabled else 'Automatic sync is off.', 'success')
    return redirect(url_for('sync_page'))


CSV_IMPORT_COLUMNS = ('ID_TRANSACTION', 'DATE', 'AMOUNT', 'CATEGORY', 'DESCRIPTION', 'PAYEE', 'TRANSACTION_TYPE')
# Column order of a header-less file (the original 5-column format).
CSV_IMPORT_POSITIONAL = {'ID_TRANSACTION': 0, 'DATE': 1, 'AMOUNT': 2, 'CATEGORY': 3, 'DESCRIPTION': 4}


def decode_uploaded_text(raw):
    """Bank exports are UTF-8 (often with a BOM) or Windows-1252."""
    try:
        return raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return raw.decode('cp1252')


@app.route('/import', methods=['POST'])
@login_required
def import_csv():
    """The Import page's CSV file: one account's transactions."""
    db = get_db()
    accounts = db.execute('SELECT * FROM accounts WHERE user_id = ? ORDER BY name',
                         (current_user.id,)).fetchall()
    categories = db.execute('SELECT * FROM categories WHERE user_id = ? ORDER BY category_type, name',
                           (current_user.id,)).fetchall()
    categories_by_id = {cat['id']: cat for cat in categories}

    file = request.files.get('file')
    if not file or not file.filename:
        flash('No file selected.', 'danger')
        return redirect(url_for('import_page', tab='csv'))

    if not file.filename.lower().endswith('.csv'):
        flash('Please upload a CSV file.', 'danger')
        return redirect(url_for('import_page', tab='csv'))

    account = next((acc for acc in accounts if str(acc['id']) == request.form.get('account_id')), None)
    if not account:
        flash('Please select an account.', 'danger')
        return redirect(url_for('import_page', tab='csv'))

    default_category_id = request.form.get('default_category_id', type=int)
    if default_category_id not in categories_by_id:
        default_category_id = None
    skip_first_row = request.form.get('skip_header') == 'on'

    try:
        content = decode_uploaded_text(file.read())
        delimiter = detect_delimiter(content[:2000])
        rows = list(csv.reader(io.StringIO(content), delimiter=delimiter))
    except Exception as e:
        flash(f'Error reading CSV file: {e}', 'danger')
        return redirect(url_for('import_page', tab='csv'))

    columns = CSV_IMPORT_POSITIONAL
    first_row_num = 1
    max_fields = None
    if skip_first_row and rows:
        header = [col.strip().lstrip('﻿').upper() for col in rows[0]]
        if not {'DATE', 'AMOUNT'} <= set(header):
            flash(
                'Invalid CSV header. Expected DATE and AMOUNT columns, optionally with '
                'ID_TRANSACTION, CATEGORY, DESCRIPTION, PAYEE and TRANSACTION_TYPE.',
                'danger'
            )
            return redirect(url_for('import_page', tab='csv'))
        columns = {name: header.index(name) for name in CSV_IMPORT_COLUMNS if name in header}
        header_len = len(rows[0])
        rows = rows[1:]
        first_row_num = 2
        # A row longer than the header had an unquoted delimiter that shifted every
        # later column. Many bank exports end each data row with a separator the
        # header lacks, so one empty extra field is fine when most rows have it.
        data_rows = [row for row in rows if any(value.strip() for value in row)]
        padded = sum(1 for row in data_rows if len(row) == header_len + 1 and not row[header_len].strip())
        max_fields = header_len + (1 if data_rows and padded * 2 > len(data_rows) else 0)

    set_user_setting(db, current_user.id, 'csv_import_account_id', account['id'])
    rules = load_category_rules(db, current_user.id)
    counts = {'inserted': 0, 'updated': 0}
    skipped_count = 0
    errors = []
    occurrences = defaultdict(int)

    for row_num, row in enumerate(rows, first_row_num):
        def cell(name):
            index = columns.get(name)
            # The 'Export Transactions (CSV)' file is accepted here, so undo its escaping.
            return spreadsheet_unescape(row[index].strip()) if index is not None and index < len(row) else ''

        if not any(value.strip() for value in row):
            continue
        if max_fields is not None and (
            len(row) > max_fields or (len(row) > header_len and row[header_len].strip())
        ):
            errors.append(f'Row {row_num}: more fields than the header (an unquoted "{delimiter}"?)')
            skipped_count += 1
            continue
        try:
            date_value = parse_import_date(cell('DATE'))
            amount = parse_amount_string(cell('AMOUNT'))
        except ValueError as exc:
            errors.append(f'Row {row_num}: {exc}')
            skipped_count += 1
            continue

        description = cell('DESCRIPTION')
        payee = cell('PAYEE')
        category_csv = cell('CATEGORY')
        trans_type = cell('TRANSACTION_TYPE').lower()
        explicit_type = trans_type in ('income', 'expense', 'transfer')
        if not explicit_type:
            trans_type = 'income' if amount >= 0 else 'expense'

        found_category_id, by_rule = match_import_category(
            current_user.id, rules, categories, description, payee, category_csv, amount=amount
        )
        matched_category_id = found_category_id or default_category_id
        matched_category = categories_by_id.get(matched_category_id)
        # This app's own CSV export is accepted here: its CATEGORY is one of your
        # categories (say an expense category "Ahorros") and its TRANSACTION_TYPE is
        # explicit, so the transfer-like-name guess only applies to other files.
        own_category = any(
            cat['name'].strip().lower() == category_csv.strip().lower() and cat['category_type'] != 'transfer'
            for cat in categories
        )
        # Without a TRANSACTION_TYPE, a transfer category makes the row a transfer
        # regardless of amount sign; an explicit type in the file always wins (an
        # expense you filed under "Transfer" stays an expense).
        if not explicit_type and (
            (matched_category and matched_category['category_type'] == 'transfer')
            or (not by_rule and not own_category and is_transfer_like_category(category_csv))
        ):
            trans_type = 'transfer'

        id_transaction = cell('ID_TRANSACTION')
        if not id_transaction:
            # Stable id from the row content so re-importing the file updates
            # instead of duplicating (occurrence index keeps identical rows apart).
            key = (account['id'], date_value, f'{amount:.2f}', description, payee)
            occurrences[key] += 1
            id_transaction = synthetic_bank_id('csv', *key, occurrences[key])

        try:
            outcome = upsert_transaction_by_external_id(
                db, current_user.id,
                {
                    'account_id': account['id'],
                    'category_id': matched_category_id,
                    'transaction_type': trans_type,
                    'amount': amount,
                    'description': description,
                    'payee': payee,
                    'date': date_value,
                    'id_transaction': id_transaction,
                },
                [id_transaction],
                account_scope=account['id'],
            )
            counts[outcome] += 1
        except Exception as e:
            errors.append(f"Row {row_num}: {e}")
            skipped_count += 1

    db.commit()

    if counts['inserted'] or counts['updated']:
        flash(
            f"Successfully imported {counts['inserted']} new transactions and updated {counts['updated']} existing transactions.",
            'success'
        )
    if skipped_count > 0:
        flash(f'Skipped {skipped_count} rows.', 'warning')
    if errors and len(errors) <= 5:
        for error in errors:
            flash(error, 'danger')
    elif errors:
        flash(f'There were {len(errors)} errors during import.', 'danger')

    return redirect(url_for('transactions'))


@app.route('/export/transactions')
@login_required
def export_transactions():
    db = get_db()
    filters = {
        'account_id': request.args.get('account_id', type=int),
        'category_id': ('none' if request.args.get('category_id') == 'none'
                        else request.args.get('category_id', type=int)),
        'type': request.args.get('type'),
        'start_date': request.args.get('start_date'),
        'end_date': request.args.get('end_date'),
        'search': request.args.get('search', ''),
    }

    rows = fetch_transactions_export_rows(db, current_user.id, filters)
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    payload = rows_to_csv_bytes(TRANSACTION_EXPORT_HEADERS, rows)
    return send_file(
        io.BytesIO(payload),
        mimetype='text/csv',
        as_attachment=True,
        download_name=f'transactions_{timestamp}.csv',
    )


@app.route('/export/categories')
@login_required
def export_categories():
    db = get_db()
    rows = fetch_categories_export_rows(db, current_user.id)
    headers = CATEGORY_EXPORT_HEADERS
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    payload = rows_to_csv_bytes(headers, rows)
    return send_file(
        io.BytesIO(payload),
        mimetype='text/csv',
        as_attachment=True,
        download_name=f'categories_{timestamp}.csv',
    )


@app.route('/export/rules')
@login_required
def export_rules():
    db = get_db()
    rows = fetch_rules_export_rows(db, current_user.id)
    headers = ['PATTERN', 'CATEGORY_NAME', 'CATEGORY_TYPE', 'MATCH_FIELD', 'IS_REGEX', 'PRIORITY']
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    payload = rows_to_csv_bytes(headers, rows)
    return send_file(
        io.BytesIO(payload),
        mimetype='text/csv',
        as_attachment=True,
        download_name=f'rules_{timestamp}.csv',
    )


@app.route('/export/full.zip')
@login_required
def export_full_zip():
    db = get_db()
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')

    account_rows = fetch_accounts_export_rows(db, current_user.id)
    category_rows = fetch_categories_export_rows(db, current_user.id)
    rule_rows = fetch_rules_export_rows(db, current_user.id)
    tx_rows = fetch_transactions_export_rows(db, current_user.id)

    headers_accounts = ACCOUNT_EXPORT_HEADERS
    headers_categories = CATEGORY_EXPORT_HEADERS
    headers_rules = ['PATTERN', 'CATEGORY_NAME', 'CATEGORY_TYPE', 'MATCH_FIELD', 'IS_REGEX', 'PRIORITY']

    package_bytes = io.BytesIO()
    with zipfile.ZipFile(package_bytes, mode='w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('accounts.csv', rows_to_csv_bytes(headers_accounts, account_rows))
        archive.writestr('categories.csv', rows_to_csv_bytes(headers_categories, category_rows))
        archive.writestr('rules.csv', rows_to_csv_bytes(headers_rules, rule_rows))

        grouped_transactions = defaultdict(list)
        for row in tx_rows:
            grouped_transactions[row['ACCOUNT_NAME']].append(row)

        used_names = set()
        for account_name, rows in grouped_transactions.items():
            # "Revolut €" and "Revolut $" share a slug, and a repeated member name
            # makes /import/full refuse the whole backup. Restore reads every
            # transactions*.csv and takes the account from each row, so any name works.
            slug = slugify_filename(account_name)
            name, suffix = f'transactions_{slug}.csv', 1
            while name in used_names:
                suffix += 1
                name = f'transactions_{slug}_{suffix}.csv'
            used_names.add(name)
            archive.writestr(name, rows_to_csv_bytes(TRANSACTION_EXPORT_HEADERS, rows))

        manifest = {
            'format_version': '1.0',
            'generated_at': datetime.now().isoformat(),
            'user_id': current_user.id,
            'counts': {
                'accounts': len(account_rows),
                'categories': len(category_rows),
                'rules': len(rule_rows),
                'transactions': len(tx_rows),
            },
        }
        archive.writestr('manifest.json', json.dumps(manifest, indent=2))

    package_bytes.seek(0)
    return send_file(
        package_bytes,
        mimetype='application/zip',
        as_attachment=True,
        download_name=f'financetracker_backup_{timestamp}.zip',
    )


@app.route('/export/database')
@login_required
def export_database():
    """Lossless backup: a consistent snapshot of the whole SQLite database
    (investments, budgets, settings and all). Restore by replacing finance.db."""
    db = get_db()
    if db.execute('SELECT COUNT(*) FROM users').fetchone()[0] > 1:
        flash('The database backup contains every user, so it is only available while you are the only user.', 'warning')
        return redirect(url_for('options'))

    snapshot = sqlite3.connect(':memory:')
    try:
        db.backup(snapshot)
        # Rebuild the copy so free pages (old deleted rows) are not in the download.
        snapshot.execute('VACUUM')
        payload = snapshot.serialize()
    finally:
        snapshot.close()
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    return send_file(
        io.BytesIO(payload),
        mimetype='application/vnd.sqlite3',
        as_attachment=True,
        download_name=f'finance_{timestamp}.db',
    )


@app.route('/export/full.xlsx')
@login_required
def export_full_xlsx():
    try:
        openpyxl = importlib.import_module('openpyxl')
    except ImportError:
        flash('openpyxl is required for XLSX export. Install it from requirements.txt.', 'danger')
        return redirect(url_for('import_page', tab='backup'))

    db = get_db()
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')

    account_rows = fetch_accounts_export_rows(db, current_user.id)
    category_rows = fetch_categories_export_rows(db, current_user.id)
    rule_rows = fetch_rules_export_rows(db, current_user.id)
    tx_rows = fetch_transactions_export_rows(db, current_user.id)

    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)

    def write_sheet(name, headers, rows):
        ws = workbook.create_sheet(name)
        ws.append(headers)
        for row in rows:
            ws.append([row.get(header, '') for header in headers])
            for cell in ws[ws.max_row]:
                if cell.data_type == 'f':
                    # openpyxl turns text starting with '=' into a formula; keep it text.
                    cell.data_type = 's'

    metadata_rows = [
        {'KEY': 'format_version', 'VALUE': '1.0'},
        {'KEY': 'generated_at', 'VALUE': datetime.now().isoformat()},
        {'KEY': 'user_id', 'VALUE': str(current_user.id)},
        {'KEY': 'accounts_count', 'VALUE': str(len(account_rows))},
        {'KEY': 'categories_count', 'VALUE': str(len(category_rows))},
        {'KEY': 'rules_count', 'VALUE': str(len(rule_rows))},
        {'KEY': 'transactions_count', 'VALUE': str(len(tx_rows))},
    ]

    write_sheet('Metadata', ['KEY', 'VALUE'], metadata_rows)
    write_sheet('Accounts', ACCOUNT_EXPORT_HEADERS, account_rows)
    write_sheet('Categories', CATEGORY_EXPORT_HEADERS, category_rows)
    write_sheet('Rules', ['PATTERN', 'CATEGORY_NAME', 'CATEGORY_TYPE', 'MATCH_FIELD', 'IS_REGEX', 'PRIORITY'], rule_rows)
    write_sheet('Transactions', TRANSACTION_EXPORT_HEADERS, tx_rows)

    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)

    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'financetracker_backup_{timestamp}.xlsx',
    )


@app.route('/import/categories', methods=['POST'])
@login_required
def import_categories_csv():
    if 'categories_file' not in request.files:
        flash('No categories file selected.', 'danger')
        return redirect(url_for('import_page', tab='backup'))

    file = request.files['categories_file']
    if not file or not file.filename:
        flash('No categories file selected.', 'danger')
        return redirect(url_for('import_page', tab='backup'))

    db = get_db()
    try:
        rows = csv_text_to_dict_rows(decode_uploaded_text(file.read()))
        _, inserted, updated = upsert_categories_from_rows(db, current_user.id, rows)
        db.commit()
        flash(f'Categories import complete: {inserted} inserted, {updated} updated.', 'success')
    except Exception as exc:
        flash(f'Failed to import categories: {exc}', 'danger')

    return redirect(url_for('import_page', tab='backup'))


@app.route('/import/rules', methods=['POST'])
@login_required
def import_rules_csv():
    if 'rules_file' not in request.files:
        flash('No rules file selected.', 'danger')
        return redirect(url_for('import_page', tab='backup'))

    file = request.files['rules_file']
    if not file or not file.filename:
        flash('No rules file selected.', 'danger')
        return redirect(url_for('import_page', tab='backup'))

    db = get_db()
    try:
        rows = csv_text_to_dict_rows(decode_uploaded_text(file.read()))
        categories = db.execute(
            'SELECT id, name, category_type FROM categories WHERE user_id = ?',
            (current_user.id,),
        ).fetchall()
        category_cache = {normalized_key(row['name'], row['category_type']): row['id'] for row in categories}

        inserted, updated, skipped, errors = upsert_rules_from_rows(db, current_user.id, rows, category_cache)
        db.commit()

        flash(
            f'Rules import complete: {inserted} inserted, {updated} updated, {skipped} skipped.',
            'success',
        )
        if errors:
            flash(f'Rules import warnings: {len(errors)} issue(s).', 'warning')
    except Exception as exc:
        flash(f'Failed to import rules: {exc}', 'danger')

    return redirect(url_for('import_page', tab='backup'))


def backup_member_rows(package, name):
    """Rows of one CSV in a backup ZIP; errors name the file, since every member has a line 4."""
    try:
        return csv_text_to_dict_rows(decode_uploaded_text(package.read(name)))
    except (ValueError, csv.Error) as exc:
        raise ValueError(f'{name}: {exc}') from None


def check_backup_zip_limits(package):
    """Uncompressed-size limits: per member, in total, and no duplicate names
    (a repeated name would be read again and again past the per-member check)."""
    members = package.infolist()
    names = [member.filename for member in members]
    if (
        len(members) > BACKUP_MAX_MEMBERS
        or len(set(names)) != len(names)
        or any(member.file_size > BACKUP_MAX_MEMBER_BYTES for member in members)
        or sum(member.file_size for member in members) > BACKUP_MAX_TOTAL_BYTES
    ):
        raise ValueError('Backup package is too large or malformed.')


@app.route('/import/full', methods=['POST'])
@login_required
def import_full_package():
    if 'package_file' not in request.files:
        flash('No backup package selected.', 'danger')
        return redirect(url_for('import_page', tab='backup'))

    file = request.files['package_file']
    if not file or not file.filename:
        flash('No backup package selected.', 'danger')
        return redirect(url_for('import_page', tab='backup'))

    filename = file.filename.lower()
    db = get_db()

    account_rows = []
    category_rows = []
    rule_rows = []
    transaction_rows = []

    try:
        if filename.endswith('.zip'):
            package = zipfile.ZipFile(io.BytesIO(file.read()))
            check_backup_zip_limits(package)

            if 'accounts.csv' in package.namelist():
                account_rows = backup_member_rows(package, 'accounts.csv')
            if 'categories.csv' in package.namelist():
                category_rows = backup_member_rows(package, 'categories.csv')
            if 'rules.csv' in package.namelist():
                rule_rows = backup_member_rows(package, 'rules.csv')

            for name in package.namelist():
                lower_name = name.lower()
                if lower_name.startswith('transactions') and lower_name.endswith('.csv'):
                    transaction_rows.extend(backup_member_rows(package, name))

        elif filename.endswith('.xlsx'):
            raw = file.read()
            # An .xlsx is a ZIP too: refuse decompression bombs before openpyxl parses it.
            check_backup_zip_limits(zipfile.ZipFile(io.BytesIO(raw)))
            account_rows = read_xlsx_sheet_rows(io.BytesIO(raw), 'Accounts')
            category_rows = read_xlsx_sheet_rows(io.BytesIO(raw), 'Categories')
            rule_rows = read_xlsx_sheet_rows(io.BytesIO(raw), 'Rules')
            transaction_rows = read_xlsx_sheet_rows(io.BytesIO(raw), 'Transactions')
        else:
            flash('Unsupported package format. Use .zip or .xlsx.', 'danger')
            return redirect(url_for('import_page', tab='backup'))

        account_cache, created_accounts = upsert_accounts_from_rows(db, current_user.id, account_rows)
        category_cache, inserted_categories, updated_categories = upsert_categories_from_rows(db, current_user.id, category_rows)
        inserted_rules, updated_rules, skipped_rules, rule_errors = upsert_rules_from_rows(
            db, current_user.id, rule_rows, category_cache
        )
        imported_tx, updated_tx, skipped_tx, tx_errors = upsert_transactions_from_rows(
            db, current_user.id, transaction_rows, account_cache, category_cache
        )

        db.commit()

        flash(
            (
                f'Backup import complete. Accounts created: {created_accounts}; '
                f'Categories inserted/updated: {inserted_categories}/{updated_categories}; '
                f'Rules inserted/updated/skipped: {inserted_rules}/{updated_rules}/{skipped_rules}; '
                f'Transactions inserted/updated/skipped: {imported_tx}/{updated_tx}/{skipped_tx}.'
            ),
            'success',
        )

        warning_count = len(rule_errors) + len(tx_errors)
        if warning_count:
            flash(f'Import completed with {warning_count} warning(s).', 'warning')
    except Exception as exc:
        db.rollback()
        flash(f'Failed to import backup package: {exc}', 'danger')

    return redirect(url_for('import_page', tab='backup'))


# Category routes
@app.route('/categories')
@login_required
def categories():
    db = get_db()
    categories = db.execute('''
        SELECT c.*, COUNT(t.id) as transaction_count
        FROM categories c
        LEFT JOIN transactions t ON c.id = t.category_id
        WHERE c.user_id = ?
        GROUP BY c.id
        ORDER BY c.category_type, c.name
    ''', (current_user.id,)).fetchall()
    return render_template('categories.html', categories=categories)


@app.route('/categories/add', methods=['GET', 'POST'])
@login_required
def add_category():
    if request.method == 'POST':
        name = request.form['name'].strip()
        category_type = request.form['category_type']
        icon = request.form.get('icon', '📁').strip() or '📁'
        color = normalize_category_color(request.form.get('color'))
        expense_group = normalize_expense_group(category_type, request.form.get('expense_group'))

        if not name:
            flash('Category name is required.', 'danger')
            return render_template('category_form.html', category=None)

        db = get_db()
        db.execute(
            '''INSERT INTO categories (user_id, name, category_type, icon, color, expense_group)
               VALUES (?, ?, ?, ?, ?, ?)''',
            (current_user.id, name, category_type, icon, color, expense_group)
        )
        db.commit()
        flash('Category created successfully!', 'success')
        return redirect(url_for('categories'))

    return render_template('category_form.html', category=None)


@app.route('/categories/<int:category_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_category(category_id):
    db = get_db()
    category = db.execute('SELECT * FROM categories WHERE id = ? AND user_id = ?',
                         (category_id, current_user.id)).fetchone()

    if not category:
        flash('Category not found.', 'danger')
        return redirect(url_for('categories'))

    if request.method == 'POST':
        name = request.form['name'].strip()
        category_type = request.form['category_type']
        icon = request.form.get('icon', '📁').strip() or '📁'
        color = normalize_category_color(request.form.get('color'))
        expense_group = normalize_expense_group(category_type, request.form.get('expense_group'))

        if not name:
            flash('Category name is required.', 'danger')
            return render_template('category_form.html', category=category)

        db.execute(
            '''UPDATE categories SET name = ?, category_type = ?, icon = ?, color = ?, expense_group = ?
               WHERE id = ? AND user_id = ?''',
            (name, category_type, icon, color, expense_group, category_id, current_user.id)
        )
        db.commit()
        flash('Category updated successfully!', 'success')
        return redirect(url_for('categories'))

    return render_template('category_form.html', category=category)


@app.route('/categories/<int:category_id>/group', methods=['POST'])
@login_required
def set_category_group(category_id):
    """Change only an expense category's group, from the Categories list; back at
    the same row, so a run of categories is quick to file."""
    db = get_db()
    category = db.execute('SELECT category_type FROM categories WHERE id = ? AND user_id = ?',
                          (category_id, current_user.id)).fetchone()
    expense_group = request.form.get('expense_group')
    if not category or category['category_type'] != 'expense':
        flash('Expense category not found.', 'danger')
    elif expense_group and not normalize_expense_group('expense', expense_group):
        flash('Invalid expense group.', 'danger')
    else:
        db.execute('UPDATE categories SET expense_group = ? WHERE id = ? AND user_id = ?',
                   (normalize_expense_group('expense', expense_group), category_id, current_user.id))
        db.commit()
    return redirect(url_for('categories', _anchor=f'category-{category_id}'))


@app.route('/categories/<int:category_id>/delete', methods=['POST'])
@login_required
def delete_category(category_id):
    db = get_db()
    # Set category_id to NULL for transactions using this category
    db.execute('UPDATE transactions SET category_id = NULL WHERE category_id = ? AND user_id = ?',
               (category_id, current_user.id))
    # Rules and budgets are meaningless without their category.
    db.execute('DELETE FROM category_rules WHERE category_id = ? AND user_id = ?',
               (category_id, current_user.id))
    db.execute('DELETE FROM budgets WHERE category_id = ? AND user_id = ?',
               (category_id, current_user.id))
    db.execute('DELETE FROM categories WHERE id = ? AND user_id = ?',
               (category_id, current_user.id))
    db.commit()
    flash('Category deleted.', 'info')
    return redirect(url_for('categories'))


# Category Rules routes
@app.route('/rules')
@login_required
def category_rules():
    db = get_db()
    rules = db.execute('''
        SELECT r.*, c.name as category_name, c.icon as category_icon, c.color as category_color
        FROM category_rules r
        JOIN categories c ON r.category_id = c.id
        WHERE r.user_id = ?
        ORDER BY r.priority DESC, r.pattern
    ''', (current_user.id,)).fetchall()
    return render_template('rules.html', rules=rules)


def parse_rule_form(db):
    """Validate the add/edit rule form. Returns (fields, error_message)."""
    pattern = (request.form.get('pattern') or '').strip()
    category_id = request.form.get('category_id', type=int)
    is_regex = 1 if request.form.get('is_regex') == 'on' else 0
    match_field = 'payee' if request.form.get('match_field') == 'payee' else 'description'
    if not pattern or not category_id:
        return None, 'Pattern and category are required.'
    if not db.execute('SELECT 1 FROM categories WHERE id = ? AND user_id = ?',
                      (category_id, current_user.id)).fetchone():
        return None, 'Invalid category selected.'
    try:
        priority = int(request.form.get('priority') or 0)
    except ValueError:
        return None, 'Priority must be a whole number.'
    if is_regex:
        try:
            re.compile(pattern)
        except re.error as exc:
            return None, f'Invalid regular expression: {exc}'
    limits = {}
    for field in ('min_amount', 'max_amount'):
        text = (request.form.get(field) or '').strip().replace(',', '.')
        try:
            limits[field] = abs(float(text)) if text else None
        except ValueError:
            return None, 'Amount limits must be numbers.'
    return {
        'pattern': pattern, 'category_id': category_id, 'match_field': match_field,
        'is_regex': is_regex, 'priority': priority, **limits,
    }, None


@app.route('/rules/add', methods=['GET', 'POST'])
@login_required
def add_rule():
    db = get_db()

    if request.method == 'POST':
        fields, error = parse_rule_form(db)
        if error:
            flash(error, 'danger')
        else:
            db.execute(
                '''INSERT INTO category_rules
                   (user_id, category_id, pattern, match_field, is_regex, priority, min_amount, max_amount)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                (current_user.id, fields['category_id'], fields['pattern'], fields['match_field'],
                 fields['is_regex'], fields['priority'], fields['min_amount'], fields['max_amount'])
            )
            db.commit()
            flash('Rule created successfully!', 'success')
            return redirect(url_for('category_rules'))

    categories = db.execute('SELECT * FROM categories WHERE user_id = ? ORDER BY category_type, name',
                           (current_user.id,)).fetchall()
    return render_template('rule_form.html', rule=None, categories=categories)


@app.route('/rules/<int:rule_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_rule(rule_id):
    db = get_db()
    rule = db.execute('SELECT * FROM category_rules WHERE id = ? AND user_id = ?',
                     (rule_id, current_user.id)).fetchone()

    if not rule:
        flash('Rule not found.', 'danger')
        return redirect(url_for('category_rules'))

    if request.method == 'POST':
        fields, error = parse_rule_form(db)
        if error:
            flash(error, 'danger')
        else:
            db.execute(
                '''UPDATE category_rules SET pattern = ?, category_id = ?, match_field = ?, is_regex = ?,
                          priority = ?, min_amount = ?, max_amount = ?
                   WHERE id = ? AND user_id = ?''',
                (fields['pattern'], fields['category_id'], fields['match_field'], fields['is_regex'],
                 fields['priority'], fields['min_amount'], fields['max_amount'], rule_id, current_user.id)
            )
            db.commit()
            flash('Rule updated successfully!', 'success')
            return redirect(url_for('category_rules'))

    categories = db.execute('SELECT * FROM categories WHERE user_id = ? ORDER BY category_type, name',
                           (current_user.id,)).fetchall()
    return render_template('rule_form.html', rule=rule, categories=categories)


@app.route('/rules/<int:rule_id>/delete', methods=['POST'])
@login_required
def delete_rule(rule_id):
    db = get_db()
    db.execute('DELETE FROM category_rules WHERE id = ? AND user_id = ?',
               (rule_id, current_user.id))
    db.commit()
    flash('Rule deleted.', 'info')
    return redirect(url_for('category_rules'))


# Transaction Clearing routes
@app.route('/clear')
@login_required
def clear_transactions():
    db = get_db()

    # Get uncategorized transactions
    transactions = db.execute('''
        SELECT t.*, a.name as account_name, a.currency as account_currency
        FROM transactions t
        JOIN accounts a ON t.account_id = a.id
        WHERE t.user_id = ? AND t.category_id IS NULL
        ORDER BY t.date DESC, t.id DESC
    ''', (current_user.id,)).fetchall()

    categories = clear_page_categories(db, current_user.id)
    shortcuts = {category_id: key
                 for key, category_id in enumerate(clear_shortcuts(db, current_user.id, categories), start=1)
                 if category_id}

    return render_template('clear.html', transactions=transactions, categories=categories, shortcuts=shortcuts)


CLEAR_SHORTCUT_KEYS = 9


def clear_page_categories(db, user_id):
    return db.execute('SELECT * FROM categories WHERE user_id = ? ORDER BY category_type, name',
                      (user_id,)).fetchall()


def clear_shortcuts(db, user_id, categories):
    """The Clear page's digit keys: the category id of each key 1-9 (None when there
    are fewer categories). The keys saved in clear.shortcuts come first; a key with
    nothing saved, or whose category is gone, takes the next expense category in
    page order that has no key yet."""
    assignable = {cat['id'] for cat in categories if cat['category_type'] in ('expense', 'income')}
    saved = get_user_setting(db, user_id, 'clear.shortcuts', None)
    keys = [None] * CLEAR_SHORTCUT_KEYS
    for index, category_id in enumerate((saved if isinstance(saved, list) else [])[:CLEAR_SHORTCUT_KEYS]):
        if category_id in assignable and category_id not in keys:
            keys[index] = category_id
    unused = (cat['id'] for cat in categories if cat['category_type'] == 'expense' and cat['id'] not in keys)
    return [category_id or next(unused, None) for category_id in keys]


@app.route('/clear/shortcut', methods=['POST'])
@login_required
def set_clear_shortcut():
    """Give a digit key of the Clear page to a category. The category that had the
    key takes the new one's old key, or is left without one."""
    db = get_db()
    categories = clear_page_categories(db, current_user.id)
    keys = clear_shortcuts(db, current_user.id, categories)
    try:
        key = int(request.form.get('key', ''))
        category_id = int(request.form.get('category_id', ''))
    except ValueError:
        key = category_id = 0
    assignable = {cat['id']: cat for cat in categories if cat['category_type'] in ('expense', 'income')}
    if not 1 <= key <= CLEAR_SHORTCUT_KEYS or category_id not in assignable:
        flash('Choose a key from 1 to 9 and one of your categories.', 'danger')
        return redirect(url_for('clear_transactions'))
    if category_id in keys:
        keys[keys.index(category_id)] = keys[key - 1]
    keys[key - 1] = category_id
    set_user_setting(db, current_user.id, 'clear.shortcuts', keys)
    db.commit()
    flash(f"Key {key} now assigns {assignable[category_id]['name']}.", 'success')
    return redirect(url_for('clear_transactions'))


@app.route('/api/transaction/<int:transaction_id>/categorize', methods=['POST'])
@login_required
def api_categorize_transaction(transaction_id):
    db = get_db()
    data = request.get_json()
    category_id = data.get('category_id')

    if not category_id:
        return jsonify({'error': 'Category ID required'}), 400

    # Verify transaction belongs to user
    trans = db.execute('SELECT * FROM transactions WHERE id = ? AND user_id = ?',
                      (transaction_id, current_user.id)).fetchone()
    if not trans:
        return jsonify({'error': 'Transaction not found'}), 404

    db.execute('UPDATE transactions SET category_id = ? WHERE id = ? AND user_id = ?',
               (category_id, transaction_id, current_user.id))
    db.commit()

    return jsonify({'success': True})


@app.route('/api/transaction/<int:transaction_id>/create-rule', methods=['POST'])
@login_required
def api_create_rule_from_transaction(transaction_id):
    db = get_db()
    data = request.get_json()
    category_id = data.get('category_id')
    pattern = data.get('pattern')

    if not category_id or not pattern:
        return jsonify({'error': 'Category ID and pattern required'}), 400

    # Verify transaction belongs to user
    trans = db.execute('SELECT * FROM transactions WHERE id = ? AND user_id = ?',
                      (transaction_id, current_user.id)).fetchone()
    if not trans:
        return jsonify({'error': 'Transaction not found'}), 404

    # Create the rule
    db.execute(
        '''INSERT INTO category_rules (user_id, category_id, pattern, match_field, is_regex, priority)
           VALUES (?, ?, ?, 'description', 0, 0)''',
        (current_user.id, category_id, pattern)
    )

    # Categorize the current transaction
    db.execute('UPDATE transactions SET category_id = ? WHERE id = ? AND user_id = ?',
               (category_id, transaction_id, current_user.id))

    db.commit()

    return jsonify({'success': True})


@app.route('/api/auto-categorize', methods=['POST'])
@login_required
def api_auto_categorize_all():
    db = get_db()

    # Get all uncategorized transactions
    transactions = db.execute('''
        SELECT id, description, payee, amount FROM transactions
        WHERE user_id = ? AND category_id IS NULL AND amount <> 0
    ''', (current_user.id,)).fetchall()

    rules = load_category_rules(db, current_user.id)
    categorized_count = 0
    for trans in transactions:
        category_id = auto_categorize_transaction(
            current_user.id, trans['description'] or '', trans['payee'] or '', rules=rules,
            amount=trans['amount'],
        )
        if category_id:
            db.execute('UPDATE transactions SET category_id = ? WHERE id = ?',
                      (category_id, trans['id']))
            categorized_count += 1

    db.commit()

    return jsonify({'success': True, 'categorized': categorized_count})


# Budget routes
@app.route('/budgets')
@login_required
def budgets():
    db = get_db()
    base_currency = get_user_base_currency(current_user.id)
    ensure_daily_rates(db, base_currency)

    # Get current month
    current_month = datetime.now().strftime('%Y-%m')
    selected_month = request.args.get('month', current_month)

    # Get available months
    available_months = db.execute('''
        SELECT DISTINCT strftime('%Y-%m', date) as month
        FROM transactions
        WHERE user_id = ?
        ORDER BY month DESC
    ''', (current_user.id,)).fetchall()

    # Get budget definitions.
    budgets = db.execute('''
        SELECT b.*, c.name as category_name, c.icon as category_icon, c.color as category_color
        FROM budgets b
        JOIN categories c ON b.category_id = c.id
        WHERE b.user_id = ?
        ORDER BY c.name
    ''', (current_user.id,)).fetchall()

    # Spending net of the month's refunds in the category.
    spending_rows = db.execute(f'''
        SELECT t.category_id, {CASH_FLOW_NET_AMOUNT_SQL} AS amount, a.currency as account_currency
        FROM transactions t
        LEFT JOIN categories c ON t.category_id = c.id AND c.user_id = t.user_id
        JOIN accounts a ON t.account_id = a.id
        WHERE t.user_id = ?
          AND {CASH_FLOW_ROW_SQL} AND {CASH_FLOW_SIDE_SQL} = 'expense'
          AND strftime('%Y-%m', t.date) = ?
    ''', (current_user.id, selected_month)).fetchall()

    spent_by_category = defaultdict(float)
    for row in spending_rows:
        spent_by_category[row['category_id']] += convert_amount(
            db,
            row['amount'],
            row['account_currency'],
            base_currency,
        )

    budget_items = []
    for budget in budgets:
        item = dict(budget)
        item['spent'] = spent_by_category.get(budget['category_id'], 0.0)
        budget_items.append(item)

    # Calculate totals
    total_budget = sum(b['amount'] for b in budget_items)
    total_spent = sum(b['spent'] for b in budget_items)

    return render_template('budgets.html',
                         budgets=budget_items,
                         selected_month=selected_month,
                         available_months=available_months,
                         total_budget=total_budget,
                         total_spent=total_spent,
                         base_currency=base_currency)


@app.route('/budgets/add', methods=['GET', 'POST'])
@login_required
def add_budget():
    db = get_db()

    if request.method == 'POST':
        category_id = request.form['category_id']
        amount = form_amount('amount', 'Amount')

        if not category_id or amount <= 0:
            flash('Please select a category and enter a valid amount.', 'danger')
        else:
            # Check if budget already exists for this category
            existing = db.execute(
                'SELECT id FROM budgets WHERE user_id = ? AND category_id = ?',
                (current_user.id, category_id)
            ).fetchone()

            if existing:
                flash('A budget already exists for this category. Edit the existing one instead.', 'warning')
            else:
                db.execute(
                    'INSERT INTO budgets (user_id, category_id, amount) VALUES (?, ?, ?)',
                    (current_user.id, category_id, amount)
                )
                db.commit()
                flash('Budget created successfully!', 'success')
                return redirect(url_for('budgets'))

    # Get expense categories without existing budgets
    categories = db.execute('''
        SELECT c.* FROM categories c
        LEFT JOIN budgets b ON c.id = b.category_id AND b.user_id = ?
        WHERE c.user_id = ? AND c.category_type = 'expense' AND b.id IS NULL
        ORDER BY c.name
    ''', (current_user.id, current_user.id)).fetchall()

    return render_template('budget_form.html', budget=None, categories=categories)


@app.route('/budgets/<int:budget_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_budget(budget_id):
    db = get_db()
    budget = db.execute('''
        SELECT b.*, c.name as category_name, c.icon as category_icon
        FROM budgets b
        JOIN categories c ON b.category_id = c.id
        WHERE b.id = ? AND b.user_id = ?
    ''', (budget_id, current_user.id)).fetchone()

    if not budget:
        flash('Budget not found.', 'danger')
        return redirect(url_for('budgets'))

    if request.method == 'POST':
        amount = form_amount('amount', 'Amount')

        if amount <= 0:
            flash('Please enter a valid amount.', 'danger')
        else:
            db.execute(
                'UPDATE budgets SET amount = ? WHERE id = ? AND user_id = ?',
                (amount, budget_id, current_user.id)
            )
            db.commit()
            flash('Budget updated successfully!', 'success')
            return redirect(url_for('budgets'))

    return render_template('budget_form.html', budget=budget, categories=[])


@app.route('/budgets/<int:budget_id>/delete', methods=['POST'])
@login_required
def delete_budget(budget_id):
    db = get_db()
    db.execute('DELETE FROM budgets WHERE id = ? AND user_id = ?',
               (budget_id, current_user.id))
    db.commit()
    flash('Budget deleted.', 'info')
    return redirect(url_for('budgets'))


# Reports routes
@app.route('/reports')
@login_required
def reports():
    """Income & Spending over a period: the last 12 complete months or a calendar year."""
    db = get_db()
    uid = current_user.id
    base_currency = get_user_base_currency(uid)
    ensure_daily_rates(db, base_currency)

    current_month = datetime.now().strftime('%Y-%m')
    period = cash_flow_period(db, uid, request.args.get('period', '12m'), current_month)
    chart_data = monthly_cash_flow(db, uid, base_currency, period['chart_months'])
    summary = cash_flow_summary([row for row in chart_data if row['month'] in period['months']])
    expense_categories = category_totals(db, uid, base_currency, period['months'])
    income_categories = category_totals(db, uid, base_currency, period['months'], 'income')
    split = income_split(summary, expense_categories)
    savings = savings_destinations(db, uid, base_currency, period['months'], summary['savings'])

    top_payees = []
    if period['months']:
        payee_map = {}
        for row in db.execute(f'''
            SELECT t.payee, {CASH_FLOW_NET_AMOUNT_SQL} AS amount, a.currency AS account_currency
            FROM transactions t
            LEFT JOIN categories c ON t.category_id = c.id AND c.user_id = t.user_id
            JOIN accounts a ON t.account_id = a.id
            WHERE t.user_id = ? AND {CASH_FLOW_ROW_SQL} AND {CASH_FLOW_SIDE_SQL} = 'expense'
              AND t.payee IS NOT NULL AND t.payee != '' AND t.date >= ? AND t.date < ?
        ''', (uid, *month_date_range(period['months']))).fetchall():
            entry = payee_map.setdefault(row['payee'], {'payee': row['payee'], 'total': 0.0, 'count': 0})
            entry['total'] += convert_amount(db, row['amount'], row['account_currency'], base_currency)
            entry['count'] += 1
        top_payees = sorted((entry for entry in payee_map.values() if entry['total'] > 0),
                            key=lambda item: item['total'], reverse=True)[:10]

    return render_template('reports.html',
                           period=period,
                           chart_data=chart_data,
                           summary=summary,
                           yearly=yearly_cash_flow(db, uid, base_currency, current_month),
                           expense_categories=expense_categories,
                           income_categories=income_categories,
                           split=split,
                           savings=savings,
                           top_payees=top_payees,
                           current_month=current_month,
                           base_currency=base_currency)


@app.errorhandler(413)
def upload_too_large(_error):
    flash('That file is too large (limit 25 MB).', 'danger')
    referrer = urlsplit(request.referrer or '')
    same_site = referrer.netloc == request.host and referrer.path.startswith('/')
    return redirect(referrer.path if same_site else url_for('dashboard'))


# Pages another site may not even trigger: whole-data downloads.
CROSS_SITE_BLOCKED_GET_PREFIXES = ('/export/',)


@app.before_request
def reject_cross_site_writes():
    """CSRF guard: a state-changing request must come from one of this site's own pages."""
    # Sec-Fetch-Site is set by the browser itself (pages can't forge it).
    fetch_site = request.headers.get('Sec-Fetch-Site')
    cross_site = fetch_site in ('cross-site', 'same-site')
    if request.method in ('GET', 'HEAD', 'OPTIONS'):
        if cross_site and request.path.startswith(CROSS_SITE_BLOCKED_GET_PREFIXES):
            abort(403)
        return None
    if cross_site:
        abort(403)
    source = request.headers.get('Origin') or request.headers.get('Referer')
    if source is None:
        return None  # non-browser clients (curl, tests) send neither header
    if urlsplit(source).netloc != request.host:
        abort(403)
    return None


CONTENT_SECURITY_POLICY = '; '.join((
    "default-src 'self'",
    # Bootstrap, its icons and Chart.js are served from static/vendor/, so no third-party
    # origin can run code next to your balances or the pasted Revolut cURL.
    # Inline <script> blocks and on* handlers in the templates need 'unsafe-inline'.
    "script-src 'self' 'unsafe-inline'",
    "style-src 'self' 'unsafe-inline'",
    "font-src 'self'",
    "img-src 'self' data:",
    # fetch/XHR/beacons can only reach this app (navigation is not covered by the CSP).
    "connect-src 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "object-src 'none'",
))


@app.after_request
def add_security_headers(response):
    headers = response.headers
    headers.setdefault('Content-Security-Policy', CONTENT_SECURITY_POLICY)
    headers.setdefault('X-Frame-Options', 'DENY')
    headers.setdefault('X-Content-Type-Options', 'nosniff')
    # 'same-origin', not 'no-referrer': forms rely on Origin, which no-referrer turns into 'null'.
    headers.setdefault('Referrer-Policy', 'same-origin')
    headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=(), payment=(), usb=()')
    headers.setdefault('Cross-Origin-Opener-Policy', 'same-origin')
    headers.setdefault('Cross-Origin-Resource-Policy', 'same-origin')
    if not request.path.startswith('/static/'):
        # Financial pages and exports must not be written to the browser's disk cache.
        headers['Cache-Control'] = 'no-store'
        headers.pop('Expires', None)
        headers.pop('ETag', None)
        headers.pop('Last-Modified', None)
    return response


# Initialize database on first request
@app.before_request
def before_request():
    if not hasattr(app, '_db_initialized'):
        init_db()
        app._db_initialized = True


if __name__ == '__main__':
    with app.app_context():
        init_db()
    app.run(host='127.0.0.1', port=8000, debug=os.environ.get('FLASK_DEBUG') == '1')
