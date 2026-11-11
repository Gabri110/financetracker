"""
Connectors for the Sync page: fetch data from Revolut, Trade Republic and
open-banking banks (Enable Banking), and render it as CSV in the format the
matching parser in app.py already reads. No Flask imports; app.py writes the
CSV into data/raw/<source>/ and runs the normal bank import on it.

Each connector raises SyncError with a message meant for the user.
"""

import asyncio
import calendar
import csv
import io
import json
import os
import re
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import requests

HTTP_TIMEOUT = 20
# Far above any real page of transactions; stops a broken or hostile answer
# from filling memory.
SYNC_MAX_RESPONSE_BYTES = 20 * 1024 * 1024


class SyncError(Exception):
    """A failure the user can act on (expired token, missing login, ...).
    `action` hints the UI what to offer next ('login', 'reconnect')."""

    def __init__(self, message, action=None):
        super().__init__(message)
        self.action = action


def read_response_body(response, label):
    """Body of a connector response (requested with stream=True), capped at
    SYNC_MAX_RESPONSE_BYTES. Requests are sent with allow_redirects=False: a
    redirect would carry the copied Revolut headers, or replay a POST body,
    to wherever it points, so it is refused instead."""
    try:
        if 300 <= response.status_code < 400:
            raise SyncError(f'{label} answered with a redirect (HTTP {response.status_code}); nothing was fetched.')
        body = bytearray()
        try:
            for chunk in response.iter_content(64 * 1024):
                body += chunk
                if len(body) > SYNC_MAX_RESPONSE_BYTES:
                    raise SyncError(f'{label} sent an unexpectedly large response; nothing was imported.')
        except requests.RequestException as exc:
            # With stream=True a dropped connection surfaces here, not in requests.get.
            raise SyncError(f'{label} request failed ({type(exc).__name__}).') from None
        return bytes(body)
    finally:
        response.close()


def read_json_response(response, label):
    try:
        return json.loads(read_response_body(response, label))
    except ValueError:
        raise SyncError(f'{label} returned a non-JSON response (HTTP {response.status_code}).') from None


def rows_to_csv_text(fieldnames, rows):
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction='ignore')
    writer.writeheader()
    for row in rows:
        writer.writerow({key: '' if row.get(key) is None else row.get(key) for key in fieldnames})
    return output.getvalue()


def month_end_epochs_ms(start, end):
    """Epoch (ms) of the last second of every month from start to end (dates)."""
    epochs = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        last_day = calendar.monthrange(year, month)[1]
        epochs.append(int(datetime(year, month, last_day, 23, 59, 59).timestamp()) * 1000)
        month += 1
        if month > 12:
            year, month = year + 1, 1
    return epochs


# ---------------------------------------------------------------------------
# Revolut: replays the requests the web app (app.revolut.com) makes, with the
# session of a login in a browser window the Sync page opens
# (capture_revolut_session) or of a pasted "Copy as cURL" (parse_revolut_curl).
# Ported from the RevolVer script. The session is used for one sync and never
# stored. One session reads the whole wallet and every pocket fetched on its
# own (internalPocketId): the USD/GBP fund pockets and the credit card.
# ---------------------------------------------------------------------------

REVOLUT_HOST = 'app.revolut.com'
REVOLUT_TRANSACTIONS_URL = 'https://app.revolut.com/api/retail/user/current/transactions/last'
# Not confirmed against the live web app (known from the old mobile API): a sync
# never depends on it, see fetch_revolut_wallet.
REVOLUT_WALLET_URL = 'https://app.revolut.com/api/retail/user/current/wallet'
# Asked for by the web app itself; the shape of its answer is not confirmed
# either (fetch_revolut_custom_categories reads the likely one or nothing).
REVOLUT_CUSTOM_CATEGORIES_URL = 'https://app.revolut.com/api/retail/transaction-categories/custom'
REVOLUT_PAGE_SIZE = 500
# Pages asked for within one month before giving up on it (500 rows each).
REVOLUT_MAX_PAGES_PER_MONTH = 40
REVOLUT_SESSION_EXPIRED = 'The Revolut session expired. Log in again (or copy a fresh cURL) and sync right away.'
REVOLUT_CSV_FIELDS = [
    'id', 'legId', 'type', 'state', 'startedDate', 'updatedDate', 'completedDate', 'createdDate',
    'currency', 'amount', 'fee', 'balance', 'amountWithCharges', 'description', 'reason', 'tag',
    'category', 'relatedTransactionId', 'account_id', 'account_type', 'countryCode', 'rate',
    'merchant_category', 'merchant_name', 'merchant_mcc', 'merchant_scheme', 'merchant_city',
    'merchant_country', 'merchant_state', 'merchant_postcode', 'merchant_address',
    'counterpart_amount', 'counterpart_currency', 'comment', 'cardLastFour', 'cardLabel',
]
# Headers that must not be replayed: requests sets them itself, and a copied
# 'accept-encoding: br, zstd' would return a body requests can't decode.
REVOLUT_SKIPPED_HEADERS = {'cookie', 'content-length', 'accept-encoding', 'host', 'connection'}
UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.IGNORECASE)


def parse_revolut_curl(curl_text):
    """Extract the session from a 'Copy as cURL' (bash or cmd) of the Revolut
    transactions/last request."""
    text = (curl_text or '').strip()
    # Windows "Copy as cURL (cmd)" escapes quotes and continues lines with ^.
    text = text.replace('^\\^"', '"').replace('^"', "'").replace(' ^\n', ' \n').replace('^\n', '\n')
    text = text.replace('\\\n', ' ').replace('\n', ' ')

    url_match = re.search(r"curl\s+(?:--url\s+)?['\"]([^'\"]+)", text)
    if not url_match or urlparse(url_match.group(1)).hostname != REVOLUT_HOST:
        raise SyncError('That is not a cURL of an app.revolut.com request.')
    query = parse_qs(urlparse(url_match.group(1)).query)

    headers = {}
    for name, value in re.findall(r"(?:-H|--header)\s+'([^':]+):\s*([^']*)'", text):
        headers[name.strip().lower()] = value.strip()
    for name, value in re.findall(r'(?:-H|--header)\s+"([^":]+):\s*([^"]*)"', text):
        headers.setdefault(name.strip().lower(), value.strip())

    cookie_match = re.search(r"(?:-b|--cookie)\s+'([^']+)'", text) or re.search(r'(?:-b|--cookie)\s+"([^"]+)"', text)
    cookie = cookie_match.group(1) if cookie_match else headers.get('cookie', '')

    session = {
        'cookie': cookie,
        'device_id': headers.get('x-device-id', ''),
        'wallet_id': (query.get('walletId') or [''])[0],
        'pocket_id': (query.get('internalPocketId') or [''])[0],
        'headers': {k: v for k, v in headers.items() if k not in REVOLUT_SKIPPED_HEADERS},
    }
    if not session['cookie'] or not session['device_id']:
        raise SyncError('The cURL has no session cookie or x-device-id. Copy it again from the transactions/last request.')
    if not session['wallet_id'] and not session['pocket_id']:
        raise SyncError('The cURL URL has no walletId. Copy the request made by "See all" transactions.')
    return session


def revolut_request(session, url, params=None):
    """JSON answer of a GET to Revolut's web API with the session's headers. An
    expired session raises a SyncError whose action is 'login'."""
    headers = dict(session['headers'])
    headers['cookie'] = session['cookie']
    headers['x-device-id'] = session['device_id']
    try:
        response = requests.get(
            url,
            headers=headers,
            params=params,
            timeout=HTTP_TIMEOUT,
            allow_redirects=False,
            stream=True,
        )
    except requests.RequestException as exc:
        # Only the error type: requests messages can quote header values
        # (the session cookie), and flash messages live in the cookie.
        raise SyncError(f'Revolut request failed ({type(exc).__name__}).')
    if response.status_code == 401:
        raise SyncError(REVOLUT_SESSION_EXPIRED, action='login')
    payload = read_json_response(response, 'Revolut')
    if isinstance(payload, dict) and payload.get('code') == 9039:
        raise SyncError(REVOLUT_SESSION_EXPIRED, action='login')
    return payload


def fetch_revolut_transactions(session, since):
    """All transactions from `since` (a date) until now, deduped by legId: of the
    whole wallet (session['wallet_id']) or else of one pocket (session['pocket_id']).
    Each month is asked for from its end backwards, a page of REVOLUT_PAGE_SIZE at a
    time. Revolut answers with the newest rows up to a moment however old they are
    (a quiet pocket's go back years): rows from before `since` are dropped, so a
    sync never brings history from before what was asked for."""
    params = {'count': REVOLUT_PAGE_SIZE}
    if session['wallet_id']:
        params['walletId'] = session['wallet_id']
    else:
        params['internalPocketId'] = session['pocket_id']

    by_leg = {}
    for month_end in month_end_epochs_ms(since, date.today()):
        month_start = int(datetime.fromtimestamp(month_end / 1000).replace(
            day=1, hour=0, minute=0, second=0).timestamp()) * 1000
        to = month_end
        for _ in range(REVOLUT_MAX_PAGES_PER_MONTH):
            payload = revolut_request(session, REVOLUT_TRANSACTIONS_URL, {**params, 'to': to})
            if not isinstance(payload, list):
                message = payload.get('message') if isinstance(payload, dict) else None
                raise SyncError(f"Revolut returned an error: {message or payload}")
            for transaction in payload:
                leg_id = transaction.get('legId') or transaction.get('id')
                if leg_id:
                    by_leg[leg_id] = transaction
            if len(payload) < REVOLUT_PAGE_SIZE:
                break
            # A full page: the month has more. Ask again up to its oldest row
            # (the rows of that same millisecond come back and are deduped).
            oldest = min((t.get('startedDate') or t.get('createdDate') or 0 for t in payload), default=0)
            if not oldest or oldest >= to or oldest <= month_start:
                break
            to = oldest
    since_ms = int(datetime(since.year, since.month, since.day).timestamp()) * 1000
    return [
        transaction for transaction in by_leg.values()
        if (transaction.get('completedDate') or transaction.get('startedDate')
            or transaction.get('createdDate') or since_ms) >= since_ms
    ]


def fetch_revolut_wallet(session):
    """{'wallet_id', 'pockets': [{'id', 'type', 'currency', 'balance'}]} from the
    wallet endpoint, or None when it doesn't answer as expected. Never an error:
    the endpoint is a guess (REVOLUT_WALLET_URL), and an expired session is
    reported by the transactions request that follows."""
    try:
        payload = revolut_request(session, REVOLUT_WALLET_URL)
    except SyncError:
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get('pockets'), list):
        return None
    pockets = [
        {
            'id': str(pocket['id']),
            'type': str(pocket.get('type') or '').upper(),
            'currency': str(pocket.get('currency') or '').upper(),
            'balance': pocket.get('balance'),
        }
        for pocket in payload['pockets'] if isinstance(pocket, dict) and pocket.get('id')
    ]
    return {'wallet_id': str(payload.get('id') or ''), 'pockets': pockets}


def fetch_revolut_custom_categories(session):
    """{uuid: name} of the user's own Revolut categories, which transactions carry
    as ids. Never an error, and {} for anything but a list of {'id', 'name'}
    (bare, or under a key of the answer)."""
    try:
        payload = revolut_request(session, REVOLUT_CUSTOM_CATEGORIES_URL)
    except SyncError:
        return {}
    if isinstance(payload, dict):
        payload = next((value for value in payload.values() if isinstance(value, list)), [])
    if not isinstance(payload, list):
        return {}
    return {
        item['id'].lower(): item['name'].strip()
        for item in payload
        if isinstance(item, dict) and isinstance(item.get('id'), str) and UUID_RE.match(item['id'])
        and isinstance(item.get('name'), str) and item['name'].strip()
    }


# --- Revolut login window ----------------------------------------------------
# The Sync page's "Log in and sync" opens a browser window at app.revolut.com
# with Playwright. The user logs in there; the session is read from a request
# the page itself makes once logged in, so nothing is copied or pasted.

REVOLUT_LOGIN_URL = 'https://app.revolut.com/'
REVOLUT_LOGIN_TIMEOUT = 240
# Once logged in, how long the page gets to make its first requests (they name
# the wallet and the pockets).
REVOLUT_SETTLE_SECONDS = 4
REVOLUT_MAX_OBSERVED_PATHS = 80
# A Chromium browser already installed, in order of preference; REVOLUT_BROWSER_PATH
# overrides it. Without any, Playwright's own Chromium is used if it was
# installed (`uv run playwright install chromium`).
REVOLUT_BROWSER_PATHS = (
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/Applications/Brave Browser.app/Contents/MacOS/Brave Browser',
    '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
    '/Applications/Chromium.app/Contents/MacOS/Chromium',
    '/usr/bin/google-chrome',
    '/usr/bin/brave-browser',
    '/usr/bin/microsoft-edge',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
    r'C:\Program Files\Google\Chrome\Application\chrome.exe',
    r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
    r'C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe',
    r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
)
# The cookies by which Revolut recognises this browser, not who is logged in: the
# only ones kept in the window's profile, so a login isn't a new device every time.
REVOLUT_DEVICE_COOKIES = ('revo_device_id', 'revo_hardware_id')
_revolut_window_lock = threading.Lock()
_ID_SEGMENT_RE = re.compile(r'^(?:[0-9a-f]{8}-[0-9a-f-]{27}|[0-9a-f]{16,}|\d{4,})$', re.IGNORECASE)


def revolut_browser_path():
    """The browser the login window runs in, or None for Playwright's own."""
    configured = os.environ.get('REVOLUT_BROWSER_PATH')
    if configured:
        return configured
    return next((path for path in REVOLUT_BROWSER_PATHS if os.path.exists(path)), None)


def revolut_device_cookies(cookies):
    """Of a browser context's cookies, Revolut's device cookies, as add_cookies takes them."""
    kept = []
    for cookie in cookies:
        domain = (cookie.get('domain') or '').lstrip('.')
        if cookie.get('name') in REVOLUT_DEVICE_COOKIES and (domain == 'revolut.com' or domain.endswith('.revolut.com')):
            kept.append({key: cookie[key] for key in ('name', 'value', 'domain', 'path', 'expires', 'httpOnly', 'secure', 'sameSite')
                         if cookie.get(key) is not None})
    return kept


def revolut_api_url(url):
    """The parsed URL when it is a request to Revolut's web API on exactly
    app.revolut.com over https, else None."""
    parsed = urlparse(url or '')
    if parsed.scheme != 'https' or parsed.hostname != REVOLUT_HOST or not parsed.path.startswith('/api/'):
        return None
    return parsed


def revolut_url_ids(url):
    """(walletId, internalPocketId) named in a Revolut API URL ('' when absent)."""
    parsed = revolut_api_url(url)
    if not parsed:
        return '', ''
    query = parse_qs(parsed.query)
    return (query.get('walletId') or [''])[0], (query.get('internalPocketId') or [''])[0]


def revolut_api_path(url):
    """A Revolut API URL's path with its ids masked and no query, to list which
    endpoints the page called without keeping anything personal. None otherwise."""
    parsed = revolut_api_url(url)
    if not parsed:
        return None
    return '/'.join('{id}' if _ID_SEGMENT_RE.match(part) else part for part in parsed.path.split('/'))


def is_revolut_session_response(url, status, request_headers):
    """Whether a response shows a logged-in session: the user's own data answered
    with 200 to a request carrying the device id."""
    parsed = revolut_api_url(url)
    return bool(
        parsed and status == 200 and parsed.path.startswith('/api/retail/user/current')
        and (request_headers or {}).get('x-device-id')
    )


def revolut_session_from_headers(headers, cookie=''):
    """The session dict parse_revolut_curl returns, from a browser request's headers."""
    headers = {
        name.lower(): value for name, value in (headers or {}).items()
        if not name.startswith(':')  # HTTP/2 pseudo-headers
    }
    return {
        'cookie': headers.get('cookie') or cookie,
        'device_id': headers.get('x-device-id', ''),
        'wallet_id': '',
        'pocket_id': '',
        'headers': {k: v for k, v in headers.items() if k not in REVOLUT_SKIPPED_HEADERS},
    }


def capture_revolut_session(profile_dir, known_wallet_id='', timeout=REVOLUT_LOGIN_TIMEOUT):
    """Open a browser window at app.revolut.com on the profile in `profile_dir`,
    wait for the user to log in and read the session from the page's own requests.
    Returns {'session', 'wallet', 'observed_pockets', 'paths'}: the session (with
    its wallet id), fetch_revolut_wallet's answer, the pocket ids and the masked
    API paths the page asked for. The profile's cookies are cleared before the
    window closes, all but Revolut's device cookies (REVOLUT_DEVICE_COOKIES), so no
    session stays on disk."""
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise SyncError('The login window needs Playwright (`uv sync`). Paste a cURL instead.') from None
    if not _revolut_window_lock.acquire(blocking=False):
        raise SyncError('A Revolut login window is already open. Log in there, or close it and try again.')
    try:
        os.makedirs(profile_dir, mode=0o700, exist_ok=True)
        seen = {'wallet_id': '', 'pockets': set(), 'paths': set(), 'response': None}

        def on_request(request):
            wallet_id, pocket_id = revolut_url_ids(request.url)
            seen['wallet_id'] = seen['wallet_id'] or wallet_id
            if pocket_id:
                seen['pockets'].add(pocket_id)
            path = revolut_api_path(request.url)
            if path and len(seen['paths']) < REVOLUT_MAX_OBSERVED_PATHS:
                seen['paths'].add(path)

        def on_response(response):
            # Only noted here; its headers are read outside the event handler.
            if not seen['response'] and is_revolut_session_response(
                    response.url, response.status, response.request.headers):
                seen['response'] = response

        options = {'headless': False}
        browser_path = revolut_browser_path()
        if browser_path:
            options['executable_path'] = browser_path
        try:
            with sync_playwright() as playwright:
                try:
                    context = playwright.chromium.launch_persistent_context(profile_dir, **options)
                except PlaywrightError:
                    raise SyncError(
                        'Could not open a browser window. Install Chrome, set REVOLUT_BROWSER_PATH to a '
                        'Chromium browser, or run `uv run playwright install chromium`.') from None
                try:
                    context.on('request', on_request)
                    context.on('response', on_response)
                    page = context.pages[0] if context.pages else context.new_page()
                    page.goto(REVOLUT_LOGIN_URL, wait_until='commit')

                    deadline = time.monotonic() + timeout
                    session = wallet = None
                    probed = False
                    settle_until = None
                    while True:
                        if time.monotonic() > deadline:
                            if session:
                                raise SyncError(
                                    'Logged in, but Revolut did not name the wallet. Open the window again and '
                                    'click "See all" under the transactions.')
                            raise SyncError('No Revolut login within a few minutes; nothing was fetched.')
                        page.wait_for_timeout(300)
                        if not session and seen['response']:
                            request = seen['response'].request
                            cookie = '; '.join(
                                f"{item['name']}={item['value']}" for item in context.cookies(REVOLUT_LOGIN_URL))
                            session = revolut_session_from_headers(request.all_headers(), cookie)
                            if not session['cookie'] or not session['device_id']:
                                session, seen['response'] = None, None
                                continue
                            settle_until = time.monotonic() + REVOLUT_SETTLE_SECONDS
                        if not session or time.monotonic() < settle_until:
                            continue
                        if not probed:
                            wallet = fetch_revolut_wallet(session)
                            probed = True
                        wallet_id = seen['wallet_id'] or (wallet or {}).get('wallet_id') or known_wallet_id
                        if wallet_id:
                            session['wallet_id'] = wallet_id
                            return {
                                'session': session,
                                'wallet': wallet,
                                'observed_pockets': sorted(seen['pockets']),
                                'paths': sorted(seen['paths']),
                            }
                finally:
                    try:
                        # Leave Revolut's page first: while it runs it writes its
                        # cookies back, and no session may stay in the profile.
                        for open_page in context.pages:
                            open_page.goto('about:blank')
                        device_cookies = revolut_device_cookies(context.cookies())
                        context.clear_cookies()
                        if device_cookies:
                            context.add_cookies(device_cookies)
                        context.close()
                    except PlaywrightError:
                        pass  # the window was already closed
        except PlaywrightError:
            # Never the error's text: it can quote the page's URL or headers.
            raise SyncError('The Revolut window was closed before the sync could start; nothing was fetched.') from None
    finally:
        _revolut_window_lock.release()


def _revolut_epoch_to_iso(value):
    if not value:
        return ''
    return datetime.fromtimestamp(value / 1000).isoformat()


def revolut_transactions_to_csv(transactions, custom_categories):
    """Flatten Revolut JSON to the RevolVer CSV columns. Custom categories come
    back as UUIDs; they're named via custom_categories ({uuid: name}).
    Returns (csv_text, unknown_category_ids)."""
    unknown = set()
    rows = []
    for t in transactions:
        merchant = t.get('merchant') or {}
        account = t.get('account') or {}
        counterpart = t.get('counterpart') or {}
        card = t.get('card') or {}
        category = t.get('category') or ''
        if UUID_RE.match(category):
            named = custom_categories.get(category.lower())
            if not named:
                unknown.add(category.lower())
            category = named or ''
        rows.append({
            'id': t.get('id'),
            'legId': t.get('legId'),
            'type': t.get('type'),
            'state': t.get('state'),
            'startedDate': _revolut_epoch_to_iso(t.get('startedDate')),
            'updatedDate': _revolut_epoch_to_iso(t.get('updatedDate')),
            'completedDate': _revolut_epoch_to_iso(t.get('completedDate')),
            'createdDate': _revolut_epoch_to_iso(t.get('createdDate')),
            'currency': t.get('currency'),
            'amount': t.get('amount'),
            'fee': t.get('fee'),
            'balance': t.get('balance'),
            'amountWithCharges': t.get('amountWithCharges'),
            'description': t.get('description'),
            'reason': t.get('reason'),
            'tag': t.get('tag'),
            'category': category,
            'relatedTransactionId': t.get('relatedTransactionId'),
            'account_id': account.get('id'),
            'account_type': account.get('type'),
            'countryCode': t.get('countryCode'),
            'rate': t.get('rate'),
            'merchant_category': merchant.get('category'),
            'merchant_name': merchant.get('name'),
            'merchant_mcc': merchant.get('mcc'),
            'merchant_scheme': merchant.get('scheme'),
            'merchant_city': merchant.get('city'),
            'merchant_country': merchant.get('country'),
            'merchant_state': merchant.get('state'),
            'merchant_postcode': merchant.get('postcode'),
            'merchant_address': merchant.get('address'),
            'counterpart_amount': counterpart.get('amount'),
            'counterpart_currency': counterpart.get('currency'),
            'comment': t.get('comment'),
            'cardLastFour': card.get('lastFour'),
            'cardLabel': card.get('label'),
        })
    rows.sort(key=lambda row: row['createdDate'] or '')
    return rows_to_csv_text(REVOLUT_CSV_FIELDS, rows), sorted(unknown)


def parse_revolver_custom_categories(ini_text):
    """{uuid: name} from the [custom.categories] section of RevolVer's config.ini."""
    mapping = {}
    in_section = False
    for line in (ini_text or '').splitlines():
        stripped = line.strip()
        if stripped.startswith('['):
            in_section = stripped.lower() == '[custom.categories]'
            continue
        if in_section and '=' in stripped and not stripped.startswith(('#', ';')):
            key, value = stripped.split('=', 1)
            if UUID_RE.match(key.strip()) and value.strip():
                mapping[key.strip().lower()] = value.strip()
    return mapping


# ---------------------------------------------------------------------------
# Trade Republic via pytr (unofficial private API). Login happens once with
# `pytr login --v2 --store_credentials` (phone + PIN stay in ~/.pytr, never in
# this app); afterwards the saved session cookies are reused, and an expired
# session is renewed by confirming a push in the Trade Republic app.
# Events are mapped to the columns of TR's official CSV export, so
# parse_trade_republic_csv handles both.
# ---------------------------------------------------------------------------

TRADE_REPUBLIC_CSV_FIELDS = [
    'datetime', 'date', 'category', 'type', 'asset_class', 'name', 'symbol', 'shares', 'price',
    'amount', 'fee', 'tax', 'currency', 'description', 'id_transaction', 'counterparty_name',
]
TR_CARD_EVENTS = {
    'CARD_TRANSACTION', 'CARD_SUCCESSFUL_TRANSACTION', 'CARD_SUCCESSFUL_ATM_WITHDRAWAL', 'CARD_ORDER_BILLED',
}
TR_CARD_REFUND_EVENTS = {'CARD_REFUND', 'CARD_TR_REFUND', 'CARD_SUCCESSFUL_OCT'}
TR_INBOUND_EVENTS = {
    'ACCOUNT_TRANSFER_INCOMING', 'BANK_TRANSACTION_INCOMING', 'INCOMING_TRANSFER', 'INCOMING_TRANSFER_DELEGATION',
    'PAYMENT_INBOUND', 'PAYMENT_INBOUND_APPLE_PAY', 'PAYMENT_INBOUND_CREDIT_CARD', 'PAYMENT_INBOUND_GOOGLE_PAY',
    'PAYMENT_INBOUND_SEPA_DIRECT_DEBIT', 'PAYMENT-SERVICE-IN-PAYMENT-DIRECT-DEBIT',
}
TR_OUTBOUND_EVENTS = {
    'BANK_TRANSACTION_OUTGOING', 'BANK_TRANSACTION_OUTGOING_SCHEDULED', 'OUTGOING_TRANSFER',
    'OUTGOING_TRANSFER_DELEGATION', 'PAYMENT_OUTBOUND', 'JUNIOR_P2P_TRANSFER',
    'CARD_AFT',  # card "account funding transaction": money sent to an account of yours elsewhere
}
# Subtitles that are a status, not the counterparty (who is then the title,
# e.g. a standing order: title = recipient, subtitle "Gesendet").
TR_STATUS_SUBTITLES = {'Gesendet'}
TR_UNMAPPED_CASH_SKIP = 'unmapped cash event'
TR_INTEREST_EVENTS = {'INTEREST_PAYOUT', 'INTEREST_PAYOUT_CREATED'}
TR_SAVEBACK_EVENTS = {'ACQUISITION_TRADE_PERK', 'BENEFITS_SAVEBACK_EXECUTION', 'SAVEBACK_AGGREGATE'}
TR_TRADE_EVENTS = {
    'BENEFITS_SPARE_CHANGE_EXECUTION', 'IPO_TRADE_EXECUTED', 'ORDER_EXECUTED', 'SAVINGS_PLAN_EXECUTED',
    'SAVINGS_PLAN_INVOICE_CREATED', 'SPARE_CHANGE_AGGREGATE', 'TRADE_CORRECTED', 'TRADE_INVOICE',
    'TRADING_SAVINGSPLAN_EXECUTED', 'TRADING_TRADE_EXECUTED',
}
TR_PRIVATE_PREPAYMENT_EVENTS = {'PRIVATE_MARKETS_ORDER_CREATED'}
TR_PRIVATE_SETTLEMENT_EVENTS = {'PRIVATE_MARKET_FUND_TRADE_EXECUTED', 'PRIVATE_MARKETS_TRADE_EXECUTED'}
TR_DIVIDEND_EVENTS = {'CREDIT'}
TR_TAX_EVENTS = {'SSP_TAX_CORRECTION', 'SSP_TAX_CORRECTION_INVOICE', 'TAX_CORRECTION', 'TAX_REFUND'}
TR_FUND_SWITCH_EVENTS = {'INTERNAL_MUTUAL_FUND_SWITCH'}
TR_SKIPPED_STATUSES = {'CANCELED', 'CANCELLED', 'FAILED', 'PENDING', 'REJECTED'}
# A fund-switch leg ("Transaction 1" / "Transaction 2"): "<shares> times <price> €".
TR_SWITCH_LEG_RE = re.compile(r'^([\d.,]+)\D+?([\d.,]+)\s*(\S*)$')
TR_CURRENCY_SYMBOLS = {'€': 'EUR', '$': 'USD', '£': 'GBP'}


def _import_pytr():
    try:
        from pytr.api import TradeRepublicApi
        from pytr.event import Event
        from pytr.timeline import Timeline
    except ImportError:
        raise SyncError('pytr is not installed. Run: pip install -r requirements.txt')
    return TradeRepublicApi, Event, Timeline


def _trade_republic_api():
    TradeRepublicApi, _, _ = _import_pytr()
    try:
        # locale 'de': pytr's event parser reads the German detail labels.
        return TradeRepublicApi(save_cookies=True, use_v2_login=True, locale='de')
    except ValueError:
        raise SyncError(
            'No Trade Republic credentials found. Run once in a terminal: '
            'pytr login --v2 --store_credentials'
        )


def trade_republic_login():
    """Start a v2 web login and block until it is confirmed in the TR app
    (pytr polls for ~2 minutes). Saves the session cookies for later syncs."""
    tr = _trade_republic_api()
    if tr.resume_websession():
        return 'already'
    try:
        tr.initiate_weblogin()
        if tr.weblogin_needs_authenticator:
            raise SyncError(
                'Your Trade Republic login needs an authenticator code. Run in a terminal: pytr login --v2'
            )
        tr.complete_weblogin()
    except TimeoutError:
        raise SyncError('The login was not confirmed in the Trade Republic app in time. Try again.')
    except (ValueError, requests.RequestException) as exc:
        raise SyncError(f'Trade Republic login failed: {exc}')
    return 'confirmed'


def fetch_trade_republic_events(since, cache_dir):
    """Raw timeline events (with details) newer than `since` (a date or None)."""
    _, _, Timeline = _import_pytr()
    tr = _trade_republic_api()
    if not tr.resume_websession():
        raise SyncError('The Trade Republic session expired.', 'login')
    # pytr keeps subscriptions on the class; drop leftovers from an earlier sync.
    tr.subscriptions.clear()
    not_before = datetime.combine(since, datetime.min.time()).timestamp() if since else 0.0
    timeline = Timeline(tr, cache_dir, not_before=not_before, store_event_database=False)
    try:
        asyncio.run(timeline.tl_loop())
    except Exception as exc:  # websocket / API changes surface as many types
        raise SyncError(f'Trade Republic fetch failed (pytr may need an update): {exc}')
    return timeline.events


def fetch_trade_republic_portfolio():
    """Current positions TR quotes a price for, as [{isin, name, quantity, price}]
    (Decimals). Unquoted ones (e.g. private-market funds) are left out."""
    try:
        from pytr.portfolio import Portfolio
    except ImportError:
        raise SyncError('pytr is not installed. Run: pip install -r requirements.txt')
    tr = _trade_republic_api()
    if not tr.resume_websession():
        raise SyncError('The Trade Republic session expired.', 'login')
    tr.subscriptions.clear()
    portfolio = Portfolio(tr)
    try:
        asyncio.run(portfolio.portfolio_loop())
    except Exception as exc:  # websocket / API changes surface as many types
        raise SyncError(f'Trade Republic portfolio fetch failed (pytr may need an update): {exc}')
    return [
        {
            'isin': pos['instrumentId'],
            'name': pos.get('name') or pos['instrumentId'],
            'quantity': Decimal(str(pos.get('netSize') or 0)),
            'price': Decimal(str(pos['price'])),
        }
        for pos in portfolio.positions
    ]


def _tr_detail_number(text):
    """Decimal from a TR detail number, German ('1.234,56') or plain ('1234.56')."""
    if ',' in text:
        text = text.replace('.', '').replace(',', '.')
    return Decimal(text)


def trade_republic_switch_legs(raw):
    """(from name, to name, [(shares, price, currency)] for the from and to fund)
    of an INTERNAL_MUTUAL_FUND_SWITCH event, or None if its details don't parse.
    pytr doesn't map this event: it moves no cash and names the funds without
    their ISINs, so the legs are read from the overview table."""
    from_name = raw.get('title') or ''
    to_name = ''
    legs = []
    for section in (raw.get('details') or {}).get('sections') or []:
        if section.get('type') != 'table':
            continue
        for item in section.get('data') or []:
            title = item.get('title') or ''
            text = ((item.get('detail') or {}).get('text') or '').strip()
            if title == 'Übertragung von' and text:
                from_name = text
            elif title == 'Umtausch in':
                to_name = text
            elif title.startswith('Transa') and (match := TR_SWITCH_LEG_RE.match(text)):
                try:
                    legs.append((
                        _tr_detail_number(match[1]), _tr_detail_number(match[2]),
                        TR_CURRENCY_SYMBOLS.get(match[3], match[3] or 'EUR'),
                    ))
                except ArithmeticError:
                    return None
    if not (from_name and to_name and len(legs) == 2):
        return None
    return from_name, to_name, legs


def trade_republic_events_to_csv(raw_events):
    """Map pytr timeline events to TR official-export rows.
    Returns (csv_text, skipped_counts)."""
    _, Event, _ = _import_pytr()
    rows = []
    skipped = {}
    switches = []
    isin_by_name = {}

    def skip(reason):
        skipped[reason] = skipped.get(reason, 0) + 1

    for raw in raw_events:
        event_type = (raw.get('eventType') or '').upper()
        if (raw.get('status') or '').upper() in TR_SKIPPED_STATUSES:
            skip(f"status {raw.get('status')}")
            continue
        try:
            event = Event.from_dict(raw)
        except Exception:
            skip(f'unparsed {event_type or "event"}')
            continue
        if event.isin and event.title:
            isin_by_name.setdefault(event.title, event.isin)
        if event_type in TR_FUND_SWITCH_EVENTS:
            # Mapped after the loop, once every fetched trade has named its ISIN.
            switches.append((raw, event))
            continue

        value = event.value if event.value is not None else (raw.get('amount') or {}).get('value')
        if value is None:
            skip(f'no amount {event_type}')
            continue
        timestamp = event.date.replace(tzinfo=None)
        # Official-export signs: fee/tax are negative, and income amounts are
        # gross (pytr's value is the net cash movement).
        fee = -abs(event.fees) if event.fees else None
        tax = -abs(event.taxes) if event.taxes else None
        base = {
            'datetime': timestamp.isoformat(timespec='seconds'),
            'date': timestamp.date().isoformat(),
            'currency': (raw.get('amount') or {}).get('currency') or 'EUR',
            'name': event.title,
            'description': ' - '.join(part for part in (raw.get('title'), raw.get('subtitle')) if part),
            'id_transaction': raw['id'],
            'fee': fee,
            'tax': tax,
        }

        def trade_row(row_type, amount, asset_class='', **extra):
            shares = abs(event.shares) if event.shares else None
            price = None
            if shares and value:
                # Buys pay the fee on top; sell proceeds arrive net of fee and tax.
                if value < 0:
                    price = round((abs(value) - abs(fee or 0)) / shares, 6)
                else:
                    price = round((value + abs(fee or 0) + abs(tax or 0)) / shares, 6)
            return {
                **base, 'category': 'TRADING', 'type': row_type, 'amount': amount,
                'symbol': event.isin or '', 'shares': shares, 'price': price,
                'asset_class': asset_class, **extra,
            }

        if event_type in TR_CARD_EVENTS:
            rows.append({**base, 'category': 'CASH', 'type': 'CARD_TRANSACTION', 'amount': value})
        elif event_type in TR_CARD_REFUND_EVENTS:
            rows.append({**base, 'category': 'CASH', 'type': 'CARD_REFUND', 'amount': value})
        elif event_type in TR_INBOUND_EVENTS:
            rows.append({**base, 'category': 'CASH', 'type': 'TRANSFER_INBOUND', 'amount': value,
                         'counterparty_name': raw.get('subtitle') or ''})
        elif event_type in TR_OUTBOUND_EVENTS:
            subtitle = raw.get('subtitle') or ''
            rows.append({**base, 'category': 'CASH', 'type': 'TRANSFER_OUTBOUND', 'amount': value,
                         'counterparty_name': event.title if not subtitle or subtitle in TR_STATUS_SUBTITLES else subtitle})
        elif event_type in TR_INTEREST_EVENTS:
            rows.append({**base, 'category': 'CASH', 'type': 'INTEREST_PAYMENT', 'amount': value + abs(tax or 0)})
        elif event_type in TR_DIVIDEND_EVENTS:
            rows.append({**base, 'category': 'CASH', 'type': 'DIVIDEND', 'amount': value + abs(tax or 0),
                         'symbol': event.isin or ''})
        elif event_type in TR_TAX_EVENTS:
            rows.append({**base, 'category': 'CASH', 'type': 'TAX_REFUND', 'amount': value})
        elif event_type in TR_SAVEBACK_EVENTS:
            # Same shape as the official export: a gross cash reward (the import
            # books the withheld tax from it) plus a buy of the net value.
            rows.append({**base, 'category': 'CASH', 'type': 'BENEFITS_SAVEBACK',
                         'amount': abs(value) + abs(tax or 0), 'id_transaction': f"{raw['id']}_reward"})
            buy = trade_row('BUY', -abs(value), tax=None)
            if buy['shares']:
                buy['price'] = round(abs(value) / buy['shares'], 6)
            rows.append(buy)
        elif event_type in TR_TRADE_EVENTS:
            rows.append(trade_row('BUY' if value < 0 else 'SELL', value))
        elif event_type in TR_PRIVATE_PREPAYMENT_EVENTS:
            # Cash pre-payment; the units arrive with the settlement event.
            rows.append(trade_row('PRIVATE_MARKET_BUY', value, 'PRIVATE_FUND', shares=None, price=None,
                                  category='CASH'))
        elif event_type in TR_PRIVATE_SETTLEMENT_EVENTS:
            rows.append(trade_row('BUY', 0, 'PRIVATE_FUND'))
        else:
            # Never drop money silently: an unmapped event that moves cash is named
            # with its amount, so the sync can warn about it.
            skip(f'{TR_UNMAPPED_CASH_SKIP} {event_type} ({value:+.2f})' if value else event_type or 'unknown event')

    for raw, event in switches:
        legs = trade_republic_switch_legs(raw)
        if not legs:
            skip(f"unparsed {raw['eventType']}")
            continue
        from_name, to_name, (from_leg, to_leg) = legs
        timestamp = event.date.replace(tzinfo=None)
        # '_from' sorts before '_to': the importer takes the units out before it
        # carries their cost in. No cash moves; the ISIN is only known if a
        # fetched trade named the fund.
        for row_type, suffix, name, (shares, price, currency) in (
            ('SWITCH_OUT', 'from', from_name, from_leg), ('SWITCH_IN', 'to', to_name, to_leg),
        ):
            rows.append({
                'datetime': timestamp.isoformat(timespec='seconds'), 'date': timestamp.date().isoformat(),
                'category': 'TRADING', 'type': row_type, 'asset_class': 'MUTUAL_FUND', 'name': name,
                'symbol': isin_by_name.get(name, ''), 'shares': shares, 'price': price, 'amount': 0,
                'currency': currency, 'description': f'Fund switch: {from_name} -> {to_name}',
                'id_transaction': f"{raw['id']}_{suffix}",
            })

    rows.sort(key=lambda row: (row['datetime'], row['id_transaction']))
    return rows_to_csv_text(TRADE_REPUBLIC_CSV_FIELDS, rows), skipped


# ---------------------------------------------------------------------------
# Enable Banking (PSD2 aggregator, free "restricted production" mode for your
# own accounts). Auth: RS256 JWT signed with the application's private key.
# Docs: https://enablebanking.com/docs/api/reference/
# ---------------------------------------------------------------------------

ENABLE_BANKING_API = 'https://api.enablebanking.com'
ENABLE_BANKING_MAX_CONSENT_DAYS = 180
ENABLE_BANKING_MAX_PAGES = 500
OPEN_BANKING_CSV_FIELDS = [
    'account_key', 'account_uid', 'id', 'booking_date', 'value_date', 'amount', 'currency',
    'description', 'payee', 'status', 'account_iban',
]


class EnableBankingClient:
    def __init__(self, app_id, key_path):
        if not app_id or not key_path:
            raise SyncError('Enable Banking is not configured: set ENABLE_BANKING_APP_ID and ENABLE_BANKING_KEY_PATH in .env.')
        try:
            with open(key_path, 'rb') as handle:
                self._private_key = handle.read()
        except OSError:
            raise SyncError(f'Enable Banking private key not found at {key_path}.')
        self.app_id = app_id

    def _token(self):
        try:
            import jwt
        except ImportError:
            raise SyncError('PyJWT is not installed. Run: pip install -r requirements.txt')
        now = int(time.time())
        return jwt.encode(
            {'iss': 'enablebanking.com', 'aud': 'api.enablebanking.com', 'iat': now, 'exp': now + 3600},
            self._private_key,
            algorithm='RS256',
            headers={'kid': self.app_id},
        )

    def _request(self, method, path, **kwargs):
        try:
            response = requests.request(
                method,
                f'{ENABLE_BANKING_API}{path}',
                headers={'Authorization': f'Bearer {self._token()}'},
                timeout=HTTP_TIMEOUT,
                allow_redirects=False,
                stream=True,
                **kwargs,
            )
        except requests.RequestException as exc:
            # Error type only: the message can quote the Authorization header.
            raise SyncError(f'Enable Banking request failed ({type(exc).__name__}).')
        if response.status_code == 401 and path.startswith('/accounts'):
            response.close()
            raise SyncError('The bank consent expired or was revoked. Reconnect the bank.', 'reconnect')
        if response.status_code >= 400:
            body = read_response_body(response, 'Enable Banking')
            try:
                payload = json.loads(body)
            except ValueError:
                payload = None
            detail = payload.get('message') if isinstance(payload, dict) else None
            detail = str(detail or body.decode('utf-8', 'replace'))
            raise SyncError(f'Enable Banking error {response.status_code}: {detail[:300]}')
        payload = read_json_response(response, 'Enable Banking')
        if not isinstance(payload, dict):
            raise SyncError('Enable Banking returned an unexpected response.')
        return payload

    def find_aspsp(self, name, country):
        aspsps = self._request('GET', '/aspsps', params={'country': country}).get('aspsps', [])
        wanted = name.lower()
        for aspsp in aspsps:
            if aspsp.get('name', '').lower() == wanted:
                return aspsp
        # Whole-word and unambiguous only: a plain substring test would match
        # 'ing' inside other banks' names and send the login to the wrong bank.
        word = re.compile(rf'\b{re.escape(wanted)}\b')
        candidates = [aspsp for aspsp in aspsps if word.search(aspsp.get('name', '').lower())]
        if len(candidates) == 1:
            return candidates[0]
        names = ', '.join(sorted(a.get('name', '') for a in aspsps))
        raise SyncError(f'{name} is not available via Enable Banking in {country}. Available: {names[:500]}')

    def start_authorization(self, aspsp, redirect_url, state):
        """Returns the bank's login URL the user must be sent to."""
        max_seconds = aspsp.get('maximum_consent_validity') or ENABLE_BANKING_MAX_CONSENT_DAYS * 86400
        days = min(ENABLE_BANKING_MAX_CONSENT_DAYS, int(max_seconds // 86400)) or 1
        valid_until = datetime.now(timezone.utc) + timedelta(days=days)
        payload = {
            'access': {'valid_until': valid_until.isoformat()},
            'aspsp': {'name': aspsp['name'], 'country': aspsp['country']},
            'state': state,
            'redirect_url': redirect_url,
            'psu_type': 'personal',
        }
        return self._request('POST', '/auth', json=payload)['url']

    def create_session(self, code):
        session = self._request('POST', '/sessions', json={'code': code})
        accounts = []
        for account in session.get('accounts', []):
            iban = ((account.get('account_id') or {}).get('iban') or '').replace(' ', '')
            accounts.append({
                'uid': account.get('uid'),
                'iban': iban,
                # Same for this account in every session (uid changes with each consent).
                'identification_hash': account.get('identification_hash') or '',
                'name': account.get('name') or account.get('product') or '',
                'currency': account.get('currency') or 'EUR',
            })
        return {
            'session_id': session.get('session_id'),
            'valid_until': (session.get('access') or {}).get('valid_until'),
            'accounts': accounts,
        }

    def fetch_balance(self, account_uid):
        balances = self._request('GET', f'/accounts/{account_uid}/balances').get('balances', [])
        # Prefer booked/closing balance types over "available" ones.
        for preferred in ('CLBD', 'ITBD', 'XPCD', 'ITAV', 'CLAV'):
            for balance in balances:
                if balance.get('balance_type') == preferred:
                    return balance.get('balance_amount') or {}
        return (balances[0].get('balance_amount') or {}) if balances else {}

    def fetch_transactions(self, account_uid, date_from):
        transactions = []
        params = {'date_from': date_from.isoformat()}
        seen_keys = set()
        while True:
            page = self._request('GET', f'/accounts/{account_uid}/transactions', params=params)
            transactions.extend(page.get('transactions', []))
            continuation_key = page.get('continuation_key')
            if not continuation_key:
                return transactions
            if continuation_key in seen_keys or len(seen_keys) >= ENABLE_BANKING_MAX_PAGES:
                raise SyncError('Enable Banking kept sending more pages; nothing was imported. Try again later.')
            seen_keys.add(continuation_key)
            params = {'date_from': date_from.isoformat(), 'continuation_key': continuation_key}


def open_banking_account_key(account):
    """Key of a consented bank account for the Import page mapping: the IBAN, else
    Enable Banking's identification_hash, which stays the same when the consent is
    renewed (the uid doesn't, so the account would need mapping again)."""
    return account['iban'] or account.get('identification_hash') or account['uid']


def open_banking_transactions_to_rows(account, transactions):
    """Normalize Enable Banking transactions of one account to CSV rows."""
    rows = []
    for t in transactions:
        status = (t.get('status') or '').upper()
        if status == 'PDNG':
            continue
        amount_info = t.get('transaction_amount') or {}
        amount = (amount_info.get('amount') or '0').strip()
        if (t.get('credit_debit_indicator') or '').upper() == 'DBIT' and not amount.startswith('-'):
            amount = f'-{amount}'
        creditor = (t.get('creditor') or {}).get('name') or ''
        debtor = (t.get('debtor') or {}).get('name') or ''
        is_debit = amount.startswith('-')
        remittance = t.get('remittance_information') or []
        if isinstance(remittance, str):
            remittance = [remittance]
        rows.append({
            'account_key': open_banking_account_key(account),
            'account_uid': account['uid'],
            'account_iban': account['iban'],
            'id': t.get('entry_reference') or t.get('transaction_id') or '',
            'booking_date': t.get('booking_date') or t.get('value_date') or t.get('transaction_date') or '',
            'value_date': t.get('value_date') or '',
            'amount': amount,
            'currency': amount_info.get('currency') or account['currency'],
            'description': ' | '.join(str(part).strip() for part in remittance if str(part).strip()),
            'payee': creditor if is_debit else debtor,
            'status': status,
        })
    return rows


def new_oauth_state():
    return uuid.uuid4().hex
