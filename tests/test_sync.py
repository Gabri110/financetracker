"""Sync page: connector output through the parsers, the saved-settings import and the
/sync routes. Connectors are stubbed, so nothing here touches the network or pytr."""
import csv
import html
import io
import os
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from werkzeug.utils import secure_filename

import app as ft
import sync_connectors
from sync_connectors import SyncError
from tests.helpers import (
    csv_text,
    make_account,
    make_holding,
    make_investment_account,
    write_xlsx,
)

IBAN_A = 'ES1100000000000000000001'
IBAN_B = 'ES2200000000000000000002'
IBAN_C = 'ES3300000000000000000003'
CUSTOM_CATEGORY = '0f8fad5b-d9cb-469f-a165-70867728950e'
UNNAMED_CATEGORY = '7c9e6679-7425-40de-944b-e07fc1f90ae7'
REVOLUT_CURL = (
    "curl 'https://app.revolut.com/api/retail/user/current/transactions/last?count=50&walletId=w-1' \\\n"
    "  -H 'accept: application/json' \\\n"
    "  -H 'x-device-id: device-1' \\\n"
    "  -H 'accept-encoding: br, zstd' \\\n"
    "  -b 'token=secret'"
)
CONSENT = {
    'session_id': 's-1',
    'valid_until': '2027-01-01T00:00:00Z',
    'accounts': [{'uid': 'uid-a', 'iban': IBAN_A, 'name': 'Cuenta', 'currency': 'EUR'}],
}


# --- shared helpers ---------------------------------------------------------

def save_setting(db, user_id, key, value):
    ft.set_user_setting(db, user_id, key, value)
    db.commit()


def setting(db, user_id, key):
    return ft.get_user_setting(db, user_id, key)


def page_text(response):
    return html.unescape(response.get_data(as_text=True))


def folder_files(source):
    folder = ft.BANK_IMPORT_SOURCES[source]['folder']
    return sorted(name for name in os.listdir(folder) if os.path.isfile(os.path.join(folder, name)))


def write_source_file(source, name, text):
    with open(os.path.join(ft.BANK_IMPORT_SOURCES[source]['folder'], name), 'w', encoding='utf-8', newline='') as handle:
        handle.write(text)


def transaction_rows(db):
    return [tuple(row) for row in db.execute(
        'SELECT id_transaction, account_id, transaction_type, amount FROM transactions ORDER BY id_transaction'
    )]


def epoch_ms(*args):
    # Midday local time, so the ISO date written by the connector is the same day.
    return int(datetime(*args).timestamp() * 1000)


def revolut_tx(leg_id, amount, day, **extra):
    return {
        'id': f'id-{leg_id}', 'legId': leg_id, 'type': 'CARD_PAYMENT', 'state': 'COMPLETED',
        'createdDate': epoch_ms(2026, 3, day, 12), 'completedDate': epoch_ms(2026, 3, day, 12),
        'currency': 'EUR', 'amount': amount, 'description': f'Shop {leg_id}', **extra,
    }


def eb_transaction(ref, amount, indicator, booking_date='2026-03-02', status='BOOK', **extra):
    return {
        'entry_reference': ref, 'transaction_amount': {'amount': amount, 'currency': 'EUR'},
        'credit_debit_indicator': indicator, 'booking_date': booking_date, 'status': status, **extra,
    }


def eb_account(uid, iban):
    return {'uid': uid, 'iban': iban, 'currency': 'EUR'}


def open_banking_csv(*accounts_and_transactions):
    rows = []
    for account, transactions in accounts_and_transactions:
        rows += sync_connectors.open_banking_transactions_to_rows(account, transactions)
    return sync_connectors.rows_to_csv_text(sync_connectors.OPEN_BANKING_CSV_FIELDS, rows)


def tr_csv(ids, start=date(2026, 2, 1)):
    """Trade Republic card payments in the official-export columns pytr output is mapped to."""
    rows = []
    for n, id_transaction in enumerate(ids):
        day = (start + timedelta(days=n)).isoformat()
        rows.append({
            'datetime': f'{day}T10:00:00', 'date': day, 'category': 'CASH', 'type': 'CARD_TRANSACTION',
            'amount': f'-{10 + n}.00', 'currency': 'EUR', 'description': f'Card {n}',
            'id_transaction': id_transaction,
        })
    return sync_connectors.rows_to_csv_text(sync_connectors.TRADE_REPUBLIC_CSV_FIELDS, rows)


def import_with_settings(db, user_id, source, settings):
    assert ft.validate_bank_import_settings(db, user_id, source, settings) is None
    return ft.run_bank_import(db, user_id, source, settings)


# --- stubbed connectors -----------------------------------------------------

@pytest.fixture
def revolut(app, monkeypatch):
    """Revolut's side of a sync: `transactions` answer the wallet, `pockets[id]` a
    pocket fetched on its own (`errors[id]` raises instead), `wallet` is the wallet
    endpoint's answer, `categories` Revolut's names for the custom categories and
    `paths` what the login window saw its page ask for."""
    fake = SimpleNamespace(transactions=[], pockets={}, errors={}, wallet=None, categories={},
                           paths=[], calls=[], windows=[])

    def fetch(session, since):
        fake.calls.append({'session': session, 'since': since})
        if session['wallet_id']:
            return list(fake.transactions)
        if session['pocket_id'] in fake.errors:
            raise fake.errors[session['pocket_id']]
        return list(fake.pockets.get(session['pocket_id'], []))

    def capture(profile_dir, known_wallet_id=''):
        fake.windows.append({'profile_dir': profile_dir, 'known_wallet_id': known_wallet_id})
        session = {'headers': {}, 'cookie': 'token=secret', 'device_id': 'device-1',
                   'wallet_id': known_wallet_id or (fake.wallet or {}).get('wallet_id') or 'w-1', 'pocket_id': ''}
        return {'session': session, 'wallet': fake.wallet, 'observed_pockets': ['cur'], 'paths': list(fake.paths)}

    monkeypatch.setattr(sync_connectors, 'fetch_revolut_transactions', fetch)
    monkeypatch.setattr(sync_connectors, 'fetch_revolut_wallet', lambda session: fake.wallet)
    monkeypatch.setattr(sync_connectors, 'fetch_revolut_custom_categories', lambda session: dict(fake.categories))
    monkeypatch.setattr(sync_connectors, 'capture_revolut_session', capture)
    return fake


def fetched_scopes(fake):
    """(wallet id or pocket id, first date asked for) of every fetch, in order."""
    return [(call['session']['wallet_id'] or call['session']['pocket_id'], call['since']) for call in fake.calls]


@pytest.fixture
def trade_republic(monkeypatch):
    fake = SimpleNamespace(csv='', positions=[])
    monkeypatch.setattr(sync_connectors, 'fetch_trade_republic_events', lambda since, cache_dir: [{}])
    monkeypatch.setattr(sync_connectors, 'trade_republic_events_to_csv', lambda events: (fake.csv, {}))
    monkeypatch.setattr(sync_connectors, 'fetch_trade_republic_portfolio', lambda: list(fake.positions))
    return fake


class FakeEnableBanking:
    def __init__(self):
        self.transactions = {}
        self.authorizations = []

    def find_aspsp(self, name, country):
        return {'name': name, 'country': country}

    def start_authorization(self, aspsp, redirect_url, state):
        self.authorizations.append({'aspsp': aspsp, 'redirect_url': redirect_url, 'state': state})
        return f'https://bank.example/auth?state={state}'

    def create_session(self, code):
        if code != 'good-code':
            raise SyncError('Invalid authorization code.')
        return CONSENT

    def fetch_transactions(self, account_uid, date_from):
        return self.transactions.get(account_uid, [])

    def fetch_balance(self, account_uid):
        return {'amount': '975.00', 'currency': 'EUR'}


@pytest.fixture
def enable_banking(monkeypatch):
    fake = FakeEnableBanking()
    monkeypatch.setattr(ft, 'enable_banking_client', lambda: fake)
    monkeypatch.delenv('ENABLE_BANKING_REDIRECT_URL', raising=False)
    return fake


# --- parsers and connector output --------------------------------------------

MYINVESTOR_HEADERS = ['Fecha de operación', 'Fecha de valor', 'Concepto', 'Importe', 'Divisa']


def test_parse_myinvestor_csv():
    text = csv_text(MYINVESTOR_HEADERS, [
        ['02/01/2026', '02/01/2026', 'Transferencia desde Revolut', '1.234,56', 'EUR'],
        ['31/01/2026', '01/02/2026', 'PERIODO 01/01/2026 31/01/2026', '0,42', 'EUR'],
        ['05/02/2026', '05/02/2026', 'Traspaso a cuenta', '-500,00', 'EUR'],
        ['05/02/2026', '05/02/2026', 'Traspaso a cuenta', '-500,00', 'EUR'],
        ['06/02/2026', '06/02/2026', 'ADM0000 ABONO PLAN AMIGO', '25', 'EUR'],
        ['06/02/2026', '06/02/2026', 'ADM0000 RETEN PLAN AMIGO', '-4,75', 'EUR'],
        ['', '06/02/2026', 'Sin fecha', '1,00', 'EUR'],
        ['07/02/2026', '07/02/2026', 'Importe roto', 'n/a', 'EUR'],
    ], delimiter=';')
    result = ft.parse_myinvestor_csv(text)
    rows = result['rows']

    # Interest is a (fixed) return, the Plan Amigo bonus promotion income with its
    # tax withheld; the rest moved money between own accounts.
    assert [(row['date'], row['amount'], row['transaction_type'], row['category_text']) for row in rows] == [
        ('2026-01-02', Decimal('1234.56'), 'transfer', ''),
        ('2026-01-31', Decimal('0.42'), 'income', 'Intereses'),
        ('2026-02-05', Decimal('-500.00'), 'transfer', ''),
        ('2026-02-05', Decimal('-500.00'), 'transfer', ''),
        ('2026-02-06', Decimal('25.00'), 'income', 'Promociones'),
        ('2026-02-06', Decimal('-4.75'), 'expense', 'Impuestos'),
    ]
    assert result['skipped'] == {'NO_DATE': 1, 'BAD_AMOUNT': 1}
    ids = [row['id_transaction'] for row in rows]
    assert len(set(ids)) == 6 and all(id_.startswith('myi_') for id_ in ids)
    # Same file, same ids: re-imports update rather than duplicate.
    assert [row['id_transaction'] for row in ft.parse_myinvestor_csv(text)['rows']] == ids


def test_open_banking_rows_round_trip_through_parser():
    text = open_banking_csv((eb_account('uid-a', IBAN_A), [
        eb_transaction('e1', '1500.00', 'CRDT', debtor={'name': 'Employer SL'},
                       remittance_information=['NOMINA', 'MARZO']),
        eb_transaction('e2', '42.10', 'DBIT', creditor={'name': 'Supermercado'},
                       remittance_information='COMPRA TARJETA'),
        eb_transaction('e3', '9.99', 'DBIT', status='PDNG'),
        eb_transaction('', '5.00', 'DBIT', remittance_information=['CUOTA']),
        eb_transaction('', '5.00', 'DBIT', remittance_information=['CUOTA']),
    ]))
    rows = ft.parse_open_banking_csv(text, 'bki')['rows']

    # The pending booking is not exported; debits come back negative.
    assert [(row['amount'], row['transaction_type']) for row in rows] == [
        (Decimal('1500.00'), 'income'),
        (Decimal('-42.10'), 'expense'),
        (Decimal('-5.00'), 'expense'),
        (Decimal('-5.00'), 'expense'),
    ]
    assert [row['id_transaction'] for row in rows[:2]] == [
        ft.open_banking_id('bki', IBAN_A, 'e1'), ft.open_banking_id('bki', IBAN_A, 'e2'),
    ]
    # Credits name the debtor, debits the creditor.
    assert [row['payee'] for row in rows[:2]] == ['Employer SL', 'Supermercado']
    assert [row['description'] for row in rows[:2]] == ['NOMINA | MARZO', 'COMPRA TARJETA']
    assert {row['mapping_key'] for row in rows} == {IBAN_A}
    # Without an entry reference the id hashes the content: distinct per occurrence, stable.
    hashed = [row['id_transaction'] for row in rows[2:]]
    assert hashed[0] != hashed[1] and all(id_.startswith('bki_') for id_ in hashed)
    assert [row['id_transaction'] for row in ft.parse_open_banking_csv(text, 'bki')['rows'][2:]] == hashed


def test_parse_open_banking_csv_skips_bad_rows():
    text = csv_text(sync_connectors.OPEN_BANKING_CSV_FIELDS, [
        [IBAN_A, 'u', 'x1', '', '', '-1.00', 'EUR', 'no date', '', 'BOOK'],
        [IBAN_A, 'u', 'x2', '2026-03-02', '', 'abc', 'EUR', 'bad amount', '', 'BOOK'],
        [IBAN_A.lower(), 'u', 'x3', '2026-03-02T10:00:00', '', '-1.00', 'EUR', 'ok', '', 'BOOK'],
    ])
    result = ft.parse_open_banking_csv(text, 'ing')

    assert result['skipped'] == {'NO_DATE': 1, 'BAD_AMOUNT': 1}
    [row] = result['rows']
    assert (row['id_transaction'], row['date'], row['mapping_key']) == (
        ft.open_banking_id('ing', IBAN_A, 'x3'), '2026-03-02', IBAN_A)


def test_revolut_transactions_round_trip_through_parser():
    text, unknown = sync_connectors.revolut_transactions_to_csv([
        revolut_tx('l1', -350, 2, merchant={'name': 'Cafe'}, category=CUSTOM_CATEGORY.upper()),
        revolut_tx('l2', -1200, 3, category=UNNAMED_CATEGORY),
        revolut_tx('l3', 5000, 4, type='TOPUP', state='PENDING'),
    ], {CUSTOM_CATEGORY: 'Coffee'})
    result = ft.parse_revolut_csv(text)
    rows = {row['id_transaction']: row for row in result['rows']}

    assert unknown == [UNNAMED_CATEGORY]
    assert result['skipped'] == {'PENDING': 1}
    assert (rows['rev_l1']['date'], rows['rev_l1']['amount']) == ('2026-03-02', Decimal('-3.50'))
    assert (rows['rev_l1']['category_text'], rows['rev_l1']['payee']) == ('Coffee', 'Cafe')
    assert rows['rev_l2']['category_text'] == ''


def test_revolut_credit_card_repayment_imports_as_spending(db, user_id):
    # Synced through the connector: the importer must not turn the repayment back
    # into a transfer because of Revolut's "transfers" label.
    text, _ = sync_connectors.revolut_transactions_to_csv([
        revolut_tx('pay', -2331, 27, id='rep-1', type='TRANSFER', description='To EUR', category='transfers',
                   account={'id': 'cur', 'type': 'CURRENT'}),
        revolut_tx('card', 2331, 27, id='rep-1', type='TRANSFER', description='From EUR', category='transfers',
                   account={'id': 'cred', 'type': 'CREDIT'}),
    ], {})
    write_source_file('revolut', '2026_03_28_sync.csv', text)
    account_id = make_account(db, user_id, 'Revolut EUR')
    import_with_settings(db, user_id, 'revolut', {
        'currency_accounts': {'EUR': account_id}, 'enabled_currencies': ['EUR'],
    })
    assert transaction_rows(db) == [('rev_pay', account_id, 'expense', 23.31)]


def revolut_fund_csv():
    """A money-market fund pocket that held 2000.00: 90 taken out, then 500 put in,
    with 1.00 of return showing in the balance in between."""
    fund = {'id': 'fund', 'type': 'SAVINGS_EXTERNAL'}
    current = {'id': 'cur', 'type': 'CURRENT'}
    text, _ = sync_connectors.revolut_transactions_to_csv([
        revolut_tx('out-f', -9000, 2, id='mv-1', type='TRANSFER', balance=191000, account=fund,
                   description='From Fondos Monetarios Flexibles', category='transfers'),
        revolut_tx('out-c', 9000, 2, id='mv-1', type='TRANSFER', balance=9000, account=current,
                   description='From Fondos Monetarios Flexibles', category='transfers'),
        revolut_tx('in-c', -50000, 5, id='mv-2', type='TRANSFER', balance=-41000, account=current,
                   description='To Fondos Monetarios Flexibles', category='transfers'),
        revolut_tx('in-f', 50000, 5, id='mv-2', type='TRANSFER', balance=241100, account=fund,
                   description='To Fondos Monetarios Flexibles', category='transfers'),
    ], {})
    return text


def test_revolut_fund_pocket_becomes_a_money_market_fund_holding(db, user_id):
    write_source_file('revolut', '2026_03_06_sync.csv', revolut_fund_csv())
    cash_id = make_account(db, user_id, 'Revolut EUR')
    settings = {'currency_accounts': {'EUR': cash_id}, 'enabled_currencies': ['EUR']}
    # Before investments were on, the pocket's legs were cash (internal transfers).
    import_with_settings(db, user_id, 'revolut', dict(settings))
    assert {row[0] for row in transaction_rows(db)} == {'rev_out-f', 'rev_out-c', 'rev_in-c', 'rev_in-f'}

    settings.update(create_investments=True, investment_account_id=make_investment_account(db, user_id, 'Funds'))
    result = import_with_settings(db, user_id, 'revolut', dict(settings))
    assert (result['ops_created'], result['holdings_created']) == (3, 1)
    # The pocket's legs left the cash account; the current-account legs stay as transfers.
    assert transaction_rows(db) == [('rev_in-c', cash_id, 'transfer', -500.0), ('rev_out-c', cash_id, 'transfer', 90.0)]

    holding = db.execute("SELECT * FROM investment_holdings WHERE asset_name = 'Fondos Monetarios Flexibles EUR'"
                         ).fetchone()
    assert (holding['asset_class'], holding['avg_cost'], holding['current_price']) == ('Money Market Fund', 2410, 2411)
    ops = [(row['operation_type'], row['amount']) for row in db.execute(
        'SELECT * FROM investment_operations ORDER BY operation_date, id')]
    assert ops == [('deposit', 2000.0), ('withdrawal', 90.0), ('deposit', 500.0)]
    assert [(row['valuation_date'], row['total_value'], row['return_amount']) for row in db.execute(
        'SELECT * FROM investment_valuations ORDER BY valuation_date')] == [
        ('2026-03-02', 1910.0, 0.0), ('2026-03-05', 2411.0, 1.0)]
    item = next(item for item in ft.build_investment_dashboard_data(db, user_id, 'EUR')['holdings']
                if item['id'] == holding['id'])
    assert item['total_return_abs_base'] == 1.0

    again = import_with_settings(db, user_id, 'revolut', dict(settings))
    assert (again['ops_created'], again['ops_skipped']) == (0, 2)
    assert db.execute('SELECT COUNT(*) FROM investment_valuations').fetchone()[0] == 2


def test_revolut_fund_history_replaces_a_hand_valued_holding(db, user_id):
    # A fund pocket valued by hand so far: its first import must not add the
    # pocket's history on top of the typed-in amount.
    write_source_file('revolut', '2026_03_06_sync.csv', revolut_fund_csv())
    funds_id = make_investment_account(db, user_id, 'Funds')
    make_holding(db, user_id, funds_id, 'Money Market Fund', 1, 2411, 2411, name='Fondos Monetarios Flexibles EUR')
    import_with_settings(db, user_id, 'revolut', {
        'currency_accounts': {'EUR': make_account(db, user_id, 'Revolut EUR')}, 'enabled_currencies': ['EUR'],
        'create_investments': True, 'investment_account_id': funds_id,
    })
    holding = db.execute("SELECT * FROM investment_holdings WHERE asset_name = 'Fondos Monetarios Flexibles EUR'"
                         ).fetchone()
    assert (holding['avg_cost'], holding['current_price']) == (2410, 2411)


def test_parse_revolut_curl():
    session = sync_connectors.parse_revolut_curl(REVOLUT_CURL)

    assert (session['cookie'], session['device_id'], session['wallet_id']) == ('token=secret', 'device-1', 'w-1')
    # Headers requests sets itself (or can't decode) are not replayed.
    assert 'accept-encoding' not in session['headers']
    assert session['headers']['accept'] == 'application/json'


@pytest.mark.parametrize('curl, message', [
    ("curl 'https://example.com/x?walletId=w' -H 'x-device-id: d' -b 'c=1'", 'not a cURL'),
    ("curl 'https://app.revolut.com/api/x?walletId=w' -H 'x-device-id: d'", 'no session cookie'),
    ("curl 'https://app.revolut.com/api/x' -H 'x-device-id: d' -b 'c=1'", 'no walletId'),
])
def test_parse_revolut_curl_rejects_incomplete_requests(curl, message):
    with pytest.raises(SyncError, match=message):
        sync_connectors.parse_revolut_curl(curl)


def test_parse_revolver_custom_categories():
    text = (
        f'[general]\n{CUSTOM_CATEGORY} = Wrong section\n'
        f'[custom.categories]\n# a comment\n{CUSTOM_CATEGORY.upper()} = Coffee\n'
        f'not-a-uuid = Ignored\n{UNNAMED_CATEGORY} =\n'
    )
    assert sync_connectors.parse_revolver_custom_categories(text) == {CUSTOM_CATEGORY: 'Coffee'}


# --- import with saved settings ----------------------------------------------

def test_open_banking_import_maps_rows_by_iban_and_is_idempotent(app, db, user_id):
    main = make_account(db, user_id, 'Bankinter main')
    savings = make_account(db, user_id, 'Bankinter savings', account_type='savings')
    write_source_file('bankinter', '2026_03_10_api.csv', open_banking_csv(
        (eb_account('uid-a', IBAN_A), [eb_transaction('a1', '1000.00', 'CRDT'), eb_transaction('a2', '25.00', 'DBIT')]),
        (eb_account('uid-b', IBAN_B), [eb_transaction('b1', '50.00', 'CRDT')]),
        (eb_account('uid-c', IBAN_C), [eb_transaction('c1', '7.00', 'DBIT')]),
    ))
    # As saved by the Import page's form: ids as strings, an IBAN left unmapped.
    settings = {
        'currency_accounts': {IBAN_A.lower(): str(main), IBAN_B: savings, IBAN_C: ''},
        'enabled_currencies': [IBAN_A, IBAN_B, IBAN_C],
    }

    first = import_with_settings(db, user_id, 'bankinter', settings)
    second = import_with_settings(db, user_id, 'bankinter', settings)

    assert (first['imported'], first['updated'], first['errors']) == (3, 0, [])
    assert (second['imported'], second['updated']) == (0, 3)
    assert sorted(transaction_rows(db), key=lambda row: row[3], reverse=True) == [
        (ft.open_banking_id('bki', IBAN_A, 'a1'), main, 'income', 1000.0),
        (ft.open_banking_id('bki', IBAN_B, 'b1'), savings, 'income', 50.0),
        (ft.open_banking_id('bki', IBAN_A, 'a2'), main, 'expense', 25.0),
    ]
    saved = setting(db, user_id, 'bank_import.bankinter')
    assert saved['currency_accounts'] == {IBAN_A: main, IBAN_B: savings}


# --- /sync routes ----------------------------------------------------------------

def test_revolut_sync_needs_one_manual_import_then_imports(client, db, user_id, revolut):
    revolut.transactions = [revolut_tx('l1', -350, 2), revolut_tx('l2', -1200, 3)]

    page = page_text(client.post('/sync/revolut', data={'curl': REVOLUT_CURL}, follow_redirects=True))
    assert 'Map its accounts once on the Import page' in page
    assert len(folder_files('revolut')) == 1  # the fetched file waits in the drop folder
    assert setting(db, user_id, 'sync.revolut')['result'] == 'needs_setup'
    assert transaction_rows(db) == []
    assert revolut.calls[0]['session']['wallet_id'] == 'w-1'
    assert revolut.calls[0]['since'] == date.today() - timedelta(days=730)

    account_id = make_account(db, user_id, 'Revolut EUR')
    save_setting(db, user_id, 'bank_import.revolut',
                 {'currency_accounts': {'EUR': account_id}, 'enabled_currencies': ['EUR']})
    page = page_text(client.post('/sync/revolut', data={'curl': REVOLUT_CURL}, follow_redirects=True))
    assert 'Revolut: imported 2 new, updated 0 existing' in page
    status = setting(db, user_id, 'sync.revolut')
    assert (status['result'], status['imported'], status['fetched']) == ('imported', 2, 2)

    # The next sync starts a month before the last one and adds no duplicates.
    page = page_text(client.post('/sync/revolut', data={'curl': REVOLUT_CURL}, follow_redirects=True))
    assert revolut.calls[-1]['since'] == date.today() - timedelta(days=ft.SYNC_FETCH_OVERLAP_DAYS)
    assert 'Revolut: imported 0 new, updated 2 existing' in page
    assert [row[0] for row in transaction_rows(db)] == ['rev_l1', 'rev_l2']


def test_revolut_sync_reports_connector_errors(client, monkeypatch):
    page = page_text(client.post('/sync/revolut', data={'curl': 'curl https://example.com'}, follow_redirects=True))
    assert 'Revolut: That is not a cURL of an app.revolut.com request.' in page

    def expired(session, since):
        raise SyncError('The Revolut session expired.')

    monkeypatch.setattr(sync_connectors, 'fetch_revolut_transactions', expired)
    response = client.post('/sync/revolut', data={'curl': REVOLUT_CURL}, follow_redirects=True)
    assert response.status_code == 200
    assert 'Revolut: The Revolut session expired.' in page_text(response)


def test_revolut_categories_are_saved(client, db, user_id):
    client.post('/sync/revolut/categories', data={'categories': f'{CUSTOM_CATEGORY} = Coffee'})
    assert setting(db, user_id, 'revolut.custom_categories') == {CUSTOM_CATEGORY: 'Coffee'}


def test_trade_republic_sync_refuses_ids_that_do_not_match_the_export(client, db, user_id, trade_republic):
    account_id = make_account(db, user_id, 'Trade Republic')
    exported_ids = [f'exp{n}' for n in range(6)]
    write_source_file('trade_republic', '2026_02_10_export.csv', tr_csv(exported_ids))
    import_with_settings(db, user_id, 'trade_republic', {'account_id': account_id})

    # pytr returns other ids for the same period: importing would duplicate every row.
    trade_republic.csv = tr_csv([f'pytr{n}' for n in range(6)])
    page = page_text(client.post('/sync/trade_republic', follow_redirects=True))
    assert 'only 0 of 6 fetched rows' in page and 'Nothing imported' in page
    assert len(transaction_rows(db)) == 6
    assert folder_files('trade_republic') == ['2026_02_10_export.csv']  # parked in pytr_cache/ instead

    trade_republic.csv = tr_csv(exported_ids + ['new1'])
    page = page_text(client.post('/sync/trade_republic', follow_redirects=True))
    assert 'Trade Republic: imported 1 new, updated 6 existing' in page
    assert len(transaction_rows(db)) == 7


ISIN = 'IE00B4L5Y983'


def tr_investment_csv():
    """Buy, sell, dividend, interest and Saveback in the official-export format
    (gross amounts, negative fee/tax)."""
    def row(id_transaction, day, category, row_type, amount, **extra):
        return {'datetime': f'2026-03-{day:02d}T10:00:00', 'date': f'2026-03-{day:02d}', 'category': category,
                'type': row_type, 'amount': amount, 'currency': 'EUR', 'id_transaction': id_transaction, **extra}
    trade = {'name': 'World ETF', 'symbol': ISIN, 'asset_class': 'FUND'}
    return sync_connectors.rows_to_csv_text(sync_connectors.TRADE_REPUBLIC_CSV_FIELDS, [
        row('buy', 1, 'TRADING', 'BUY', '-101.00', shares='2', price='50', fee='-1', **trade),
        row('sell', 2, 'TRADING', 'SELL', '59.00', shares='1', price='60', fee='-1', **trade),
        row('div', 3, 'CASH', 'DIVIDEND', '10.00', tax='-1.90', name='World ETF', symbol=ISIN),
        row('int', 4, 'CASH', 'INTEREST_PAYMENT', '5.00', tax='-0.95'),
        row('save', 5, 'CASH', 'BENEFITS_SAVEBACK', '15.00', tax='-2.85'),
        row('sell2', 6, 'TRADING', 'SELL', '600.00', shares='10', price='60', **trade),
    ])


def tr_investment_settings(db, user_id):
    return {
        'account_id': make_account(db, user_id, 'Trade Republic'),
        'investment_account_id': make_investment_account(db, user_id, 'TR Depot'),
        'create_investments': True,
    }


def test_trade_republic_import_books_trades_dividends_interest_and_saveback(db, user_id):
    write_source_file('trade_republic', '2026_03_10_export.csv', tr_investment_csv())
    settings = tr_investment_settings(db, user_id)
    result = import_with_settings(db, user_id, 'trade_republic', settings)
    # The oversized second sell has no units to take from.
    assert (result['ops_created'], result['holdings_created'], result['ops_unapplied']) == (5, 2, 1)

    etf = db.execute('SELECT * FROM investment_holdings WHERE isin = ?', (ISIN,)).fetchone()
    assert (etf['quantity'], etf['avg_cost'], etf['asset_class']) == (1.0, 50.5, 'ETF')  # fee in the cost
    ops = {row['id_transaction']: row for row in db.execute('SELECT * FROM investment_operations')}
    assert ops['tr_buy']['amount'] == 101.0
    assert ops['tr_sell']['realized_gain'] == 8.5  # (60 - 50.5) * 1 - 1 fee
    # Dividends, interest and Saveback are booked net of the withheld tax.
    assert (ops['tr_div']['operation_type'], ops['tr_div']['amount'], ops['tr_div']['holding_id']) == (
        'dividend', 8.1, etf['id'])
    returns = db.execute("SELECT * FROM investment_holdings WHERE asset_class = 'Cash'").fetchone()
    assert returns['asset_name'] == ft.TRADE_REPUBLIC_RETURNS_HOLDING and returns['quantity'] == 0
    assert [(ops[key]['holding_id'], ops[key]['amount']) for key in ('tr_int', 'tr_save')] == [
        (returns['id'], 4.05), (returns['id'], 12.15)]

    data = ft.build_investment_dashboard_data(db, user_id, 'EUR')
    assert round(data['realized_gain'], 2) == 8.5
    by_name = {holding['asset_name']: holding for holding in data['holdings']}
    assert by_name[ft.TRADE_REPUBLIC_RETURNS_HOLDING]['total_return_abs_base'] == 16.2
    assert by_name[ft.TRADE_REPUBLIC_RETURNS_HOLDING]['current_value_base'] == 0

    # Cash side: interest, Saveback and dividends stay income; the sale is a transfer.
    types = {row[0]: row[2] for row in transaction_rows(db)}
    assert types['tr_sell'] == 'transfer' and types['tr_int'] == 'income' and types['tr_save'] == 'income'
    # Withheld tax is an expense on the cash account, so its balance is net.
    assert {row[0]: (row[2], row[3]) for row in transaction_rows(db) if row[0].endswith('_tax')} == {
        'tr_div_tax': ('expense', 1.9), 'tr_int_tax': ('expense', 0.95), 'tr_save_tax': ('expense', 2.85)}

    again = import_with_settings(db, user_id, 'trade_republic', settings)
    assert (again['ops_created'], again['ops_skipped']) == (0, 5)
    assert db.execute('SELECT quantity FROM investment_holdings WHERE isin = ?', (ISIN,)).fetchone()[0] == 1.0


def test_trade_republic_sync_takes_prices_from_the_portfolio(client, db, user_id, trade_republic):
    settings = tr_investment_settings(db, user_id)
    write_source_file('trade_republic', '2026_03_10_export.csv', tr_investment_csv())
    import_with_settings(db, user_id, 'trade_republic', settings)

    trade_republic.csv = tr_investment_csv()
    trade_republic.positions = [
        {'isin': ISIN, 'name': 'World ETF', 'quantity': Decimal('1.5'), 'price': Decimal('72.25')},
        {'isin': 'DE0000000001', 'name': 'Other Fund', 'quantity': Decimal('3'), 'price': Decimal('10')},
    ]
    page = page_text(client.post('/sync/trade_republic', follow_redirects=True))
    assert 'updated the price of 1 holdings' in page
    assert 'World ETF (app 1, TR 1.5)' in page and 'Other Fund (not imported, TR has 3)' in page
    assert db.execute('SELECT current_price FROM investment_holdings WHERE isin = ?', (ISIN,)).fetchone()[0] == 72.25


def test_trade_republic_portfolio_failure_keeps_the_import(client, db, user_id, trade_republic, monkeypatch):
    account_id = make_account(db, user_id, 'Trade Republic')
    save_setting(db, user_id, 'bank_import.trade_republic', {'account_id': account_id})

    def fail():
        raise SyncError('socket closed')
    monkeypatch.setattr(sync_connectors, 'fetch_trade_republic_portfolio', fail)
    trade_republic.csv = tr_csv(['a1'])
    page = page_text(client.post('/sync/trade_republic', follow_redirects=True))
    assert 'prices not updated: socket closed' in page
    assert len(transaction_rows(db)) == 1


# --- Trade Republic fund switches -------------------------------------------------

SP500_ISIN = 'IE00000000S5'
WORLD_ISIN = 'IE00000000W1'
MONEY_ISIN = 'IE00000000M2'


def tr_raw_event(event_id, day, event_type, title, sections, **extra):
    """A pytr timeline event (with its details) as fetch_trade_republic_events returns it."""
    return {
        'id': event_id, 'timestamp': f'2026-10-{day:02d}T10:00:00.000+0000', 'title': title,
        'subtitle': '', 'eventType': event_type, 'status': None, 'details': {'id': event_id, 'sections': sections},
        **extra,
    }


def tr_switch_event(event_id, day, from_name, to_name, from_leg, to_leg):
    """INTERNAL_MUTUAL_FUND_SWITCH as TR sends it: no amount, no ISIN, German numbers."""
    def item(title, text):
        return {'title': title, 'detail': {'text': text, 'type': 'text'}, 'style': 'plain'}
    return tr_raw_event(event_id, day, 'INTERNAL_MUTUAL_FUND_SWITCH', from_name, [
        {'type': 'header', 'title': 'Traspaso 1.000,00\xa0€', 'data': {'status': 'executed'},
         'action': {'type': 'instrumentDetail', 'payload': from_name}},
        {'type': 'table', 'title': 'Übersicht', 'data': [
            {'title': 'Traspaso', 'detail': {'text': 'Abgeschlossen', 'type': 'status'}},
            item('Übertragung von', from_name),
            item('Umtausch in', to_name),
            item('Transaction 1', from_leg),
            item('Transaction 2', to_leg),
            item('Gebühr', 'Kostenlos'),
            item('Summe', '1.000,00\xa0€'),
        ]},
    ], icon='logos/issuer_fund/v2')


def test_trade_republic_fund_switch_becomes_a_sell_and_a_buy_without_cash():
    events = [
        # A savings-plan buy elsewhere in the fetch names the MSCI World fund's ISIN.
        tr_raw_event('plan1', 1, 'SAVINGS_PLAN_EXECUTED', 'World Index Fund', [
            {'type': 'header', 'title': 'Sparplan', 'data': {},
             'action': {'type': 'instrumentDetail', 'payload': WORLD_ISIN}},
        ], amount={'value': -50.0, 'currency': 'EUR'}, status='EXECUTED'),
        tr_switch_event('sw1', 5, 'S&P 500 Index Fund', 'World Index Fund',
                        '80,000000 times 12,50\xa0€', '1.000,000000 times 1,00\xa0€'),
        tr_raw_event('sw2', 6, 'INTERNAL_MUTUAL_FUND_SWITCH', 'Broken', [{'type': 'table', 'data': []}]),
    ]
    csv_out, skipped = sync_connectors.trade_republic_events_to_csv(events)
    rows = list(csv.DictReader(io.StringIO(csv_out)))

    assert skipped == {'unparsed INTERNAL_MUTUAL_FUND_SWITCH': 1}
    switch = [row for row in rows if row['type'].startswith('SWITCH')]
    assert [(row['id_transaction'], row['type'], row['name'], row['symbol'], row['shares'], row['price'],
             row['amount'], row['currency']) for row in switch] == [
        ('sw1_from', 'SWITCH_OUT', 'S&P 500 Index Fund', '', '80.000000', '12.50', '0', 'EUR'),
        ('sw1_to', 'SWITCH_IN', 'World Index Fund', WORLD_ISIN, '1000.000000', '1.00', '0', 'EUR'),
    ]
    assert switch[0]['date'] == '2026-10-05'


def tr_switch_csv():
    """Two funds bought, then S&P -> money-market fund -> World, as the pytr sync writes it."""
    def row(id_transaction, day, row_type, amount, name, symbol, shares, price, **extra):
        return {'datetime': f'2026-10-{day:02d}T10:00:00', 'date': f'2026-10-{day:02d}',
                'category': 'TRADING', 'type': row_type, 'amount': amount, 'currency': 'EUR',
                'id_transaction': id_transaction, 'name': name, 'symbol': symbol,
                'shares': shares, 'price': price, **extra}
    fund = {'asset_class': 'MUTUAL_FUND'}
    return sync_connectors.rows_to_csv_text(sync_connectors.TRADE_REPUBLIC_CSV_FIELDS, [
        row('buy_sp', 1, 'BUY', '-501.00', 'S&P 500 Index Fund', SP500_ISIN, '100', '5', fee='-1'),
        row('buy_world', 1, 'BUY', '-40.00', 'World Index Fund', WORLD_ISIN, '20', '2'),
        # Not an ISIN in sight: the switch legs name the funds only.
        row('sw1_from', 5, 'SWITCH_OUT', '0', 'S&P 500 Index Fund', '', '60', '8', **fund),
        row('sw1_to', 5, 'SWITCH_IN', '0', 'Money Market Fund', '', '0.048', '10000', **fund),
        row('sw2_from', 9, 'SWITCH_OUT', '0', 'Money Market Fund', '', '0.048', '10010', **fund),
        row('sw2_to', 9, 'SWITCH_IN', '0', 'world index fund', '', '240.24', '2', **fund),
    ])


def test_trade_republic_fund_switch_moves_units_and_cost_basis(db, user_id):
    write_source_file('trade_republic', '2026_10_10_pytr.csv', tr_switch_csv())
    settings = tr_investment_settings(db, user_id)
    result = import_with_settings(db, user_id, 'trade_republic', settings)
    assert (result['ops_created'], result['holdings_created'], result['ops_unapplied']) == (6, 3, 0)

    holdings = {row['asset_name']: row for row in db.execute('SELECT * FROM investment_holdings')}
    sp500, money, world = (holdings[name] for name in ('S&P 500 Index Fund', 'Money Market Fund', 'World Index Fund'))
    assert (sp500['quantity'], sp500['avg_cost']) == (40.0, 5.01)
    assert (money['quantity'], money['isin'], money['asset_class']) == (0.0, '', 'IF')
    # 60 S&P units cost 300.60; that basis, not the switch value (480), follows them.
    assert (world['quantity'], round(world['avg_cost'], 4)) == (260.24, round((40 + 300.6) / 260.24, 4))

    ops = {row['id_transaction']: row for row in db.execute('SELECT * FROM investment_operations')}
    assert [(ops[key]['operation_type'], ops[key]['amount'], ops[key]['realized_gain']) for key in (
        'tr_sw1_from', 'tr_sw1_to', 'tr_sw2_from', 'tr_sw2_to')] == [
        ('sell', 300.6, 0.0), ('buy', 300.6, None), ('sell', 300.6, 0.0), ('buy', 300.6, None)]
    assert ops['tr_sw2_to']['holding_id'] == world['id']
    assert ft.build_investment_dashboard_data(db, user_id, 'EUR')['realized_gain'] == 0

    # No cash moved: only the two purchases are on the cash account.
    assert [row[0] for row in transaction_rows(db)] == ['tr_buy_sp', 'tr_buy_world']

    again = import_with_settings(db, user_id, 'trade_republic', settings)
    assert (again['ops_created'], again['ops_skipped']) == (0, 6)
    assert db.execute('SELECT quantity FROM investment_holdings WHERE id = ?', (world['id'],)).fetchone()[0] == 260.24


def test_trade_republic_fund_switch_in_a_later_sync_takes_the_basis_already_moved(db, user_id):
    settings = tr_investment_settings(db, user_id)
    rows = list(csv.DictReader(io.StringIO(tr_switch_csv())))
    first, second = rows[:3], rows[3:]  # the sync window split the first switch
    write_source_file('trade_republic', '2026_10_05_pytr.csv',
                      sync_connectors.rows_to_csv_text(sync_connectors.TRADE_REPUBLIC_CSV_FIELDS, first))
    import_with_settings(db, user_id, 'trade_republic', settings)
    write_source_file('trade_republic', '2026_10_10_pytr.csv',
                      sync_connectors.rows_to_csv_text(sync_connectors.TRADE_REPUBLIC_CSV_FIELDS, second))
    import_with_settings(db, user_id, 'trade_republic', settings)

    ops = {row['id_transaction']: row for row in db.execute('SELECT * FROM investment_operations')}
    assert ops['tr_sw1_to']['amount'] == 300.6


def test_trade_republic_portfolio_gives_a_switched_in_fund_its_isin(db, user_id):
    settings = tr_investment_settings(db, user_id)
    rows = list(csv.DictReader(io.StringIO(tr_switch_csv())))[:4]  # still in the money-market fund
    write_source_file('trade_republic', '2026_10_05_pytr.csv',
                      sync_connectors.rows_to_csv_text(sync_connectors.TRADE_REPUBLIC_CSV_FIELDS, rows))
    import_with_settings(db, user_id, 'trade_republic', settings)
    save_setting(db, user_id, 'bank_import.trade_republic', settings)

    messages = ft.apply_trade_republic_portfolio(db, user_id, [
        {'isin': SP500_ISIN, 'name': 'S&P 500 Index Fund', 'quantity': Decimal('40'), 'price': Decimal('8')},
        {'isin': MONEY_ISIN, 'name': 'Money Market Fund', 'quantity': Decimal('0.048'), 'price': Decimal('10005')},
    ])
    assert messages == [('Trade Republic: updated the price of 2 holdings.', 'success')]
    money = db.execute("SELECT * FROM investment_holdings WHERE asset_name = 'Money Market Fund'").fetchone()
    assert (money['isin'], money['current_price']) == (MONEY_ISIN, 10005.0)


def test_trade_republic_portfolio_gives_private_equity_trs_quantity(db, user_id):
    # TR already counts the units of paid, unsettled savings-plan orders; other
    # holdings keep their imported quantity and only get a warning.
    settings = tr_investment_settings(db, user_id)
    save_setting(db, user_id, 'bank_import.trade_republic', settings)
    account_id = settings['investment_account_id']
    pe_id = make_holding(db, user_id, account_id, 'Private Equity Fund', 20, 100, 100, name='Private Equity')
    etf_id = make_holding(db, user_id, account_id, 'ETF', 5, 50, 50, name='World ETF')
    db.execute("UPDATE investment_holdings SET isin = 'LU0000000PE1' WHERE id = ?", (pe_id,))
    db.execute('UPDATE investment_holdings SET isin = ? WHERE id = ?', (ISIN, etf_id))
    db.commit()

    messages = ft.apply_trade_republic_portfolio(db, user_id, [
        {'isin': 'LU0000000PE1', 'name': 'Private Equity', 'quantity': Decimal('21.5'), 'price': Decimal('104')},
        {'isin': ISIN, 'name': 'World ETF', 'quantity': Decimal('6'), 'price': Decimal('52')},
    ])
    assert messages == [
        ('Trade Republic: updated the price of 2 holdings.', 'success'),
        ('Trade Republic: took the quantity of 1 private-equity holdings from TR.', 'info'),
        ('Trade Republic: quantities differ from your TR portfolio: World ETF (app 5, TR 6).', 'warning'),
    ]
    rows = {row['id']: row for row in db.execute('SELECT * FROM investment_holdings')}
    assert (rows[pe_id]['quantity'], rows[pe_id]['avg_cost'], rows[pe_id]['current_price']) == (21.5, 100, 104)
    assert rows[etf_id]['quantity'] == 5


def test_bank_connection_checks_the_oauth_state(client, db, user_id, enable_banking):
    response = client.post('/sync/bank/bankinter/connect')
    # A forwarding page, not a 302: CSP form-action 'self' blocks POST redirects off-site.
    assert response.status_code == 200
    [authorization] = enable_banking.authorizations
    assert f'content="0;url=https://bank.example/auth?state={authorization["state"]}"' in response.get_data(as_text=True)
    assert authorization['aspsp'] == {'name': 'Bankinter', 'country': 'ES'}
    assert authorization['redirect_url'] == 'http://localhost/sync/callback'

    # A callback with another state (a link that didn't start here) is refused and
    # leaves the pending connection alone, so a forged link can't cancel it.
    page = page_text(client.get('/sync/callback?code=good-code&state=forged', follow_redirects=True))
    assert 'did not start here' in page
    assert setting(db, user_id, 'enable_banking.bankinter') is None

    state = authorization['state']
    page = page_text(client.get(f'/sync/callback?code=good-code&state={state}', follow_redirects=True))
    assert 'Bankinter: connected 1 account(s), consent valid until 2027-01-01' in page
    assert setting(db, user_id, 'enable_banking.bankinter') == CONSENT

    # The state is used up: replaying the same callback is refused.
    page = page_text(client.get(f'/sync/callback?code=good-code&state={state}', follow_redirects=True))
    assert 'did not start here' in page


def test_bank_connection_manual_callback_and_cancel(client, db, user_id, enable_banking):
    client.post('/sync/bank/ing/connect')
    state = enable_banking.authorizations[-1]['state']
    page = page_text(client.post('/sync/callback/manual', data={
        'redirected_url': f'https://my.example/landing?code=good-code&state={state}',
    }, follow_redirects=True))
    assert 'ING: connected 1 account(s)' in page
    assert setting(db, user_id, 'enable_banking.ing') == CONSENT

    client.post('/sync/bank/bankinter/connect')
    state = enable_banking.authorizations[-1]['state']
    page = page_text(client.get(
        f'/sync/callback?error=access_denied&error_description=User+cancelled&state={state}', follow_redirects=True
    ))
    assert 'Bank connection cancelled: User cancelled' in page
    assert setting(db, user_id, 'enable_banking.bankinter') is None


@pytest.mark.parametrize('path', ['/sync/bank/b100/connect', '/sync/bank/revolut', '/sync/bank/nope'])
def test_bank_routes_only_accept_open_banking_sources(client, enable_banking, path):
    assert 'Unknown bank.' in page_text(client.post(path, follow_redirects=True))
    assert enable_banking.authorizations == []


def test_sync_all_runs_every_connected_source(client, db, user_id, revolut, enable_banking, monkeypatch):
    revolut_account = make_account(db, user_id, 'Revolut EUR')
    bank_account = make_account(db, user_id, 'Bankinter')
    save_setting(db, user_id, 'bank_import.revolut',
                 {'currency_accounts': {'EUR': revolut_account}, 'enabled_currencies': ['EUR']})
    save_setting(db, user_id, 'bank_import.bankinter',
                 {'currency_accounts': {IBAN_A: bank_account}, 'enabled_currencies': [IBAN_A]})
    save_setting(db, user_id, 'enable_banking.bankinter', CONSENT)
    revolut.transactions = [revolut_tx('l1', -350, 2)]
    enable_banking.transactions['uid-a'] = [eb_transaction('a1', '1000.00', 'CRDT'), eb_transaction('a2', '25.00', 'DBIT')]
    trade_republic_runs = []
    monkeypatch.setattr(ft, 'sync_trade_republic', lambda *args: trade_republic_runs.append(args) or [])

    page = page_text(client.post('/sync/all', data={'curl': REVOLUT_CURL}, follow_redirects=True))

    assert 'Revolut: imported 1 new' in page and 'Bankinter: imported 2 new' in page
    assert trade_republic_runs == []  # never imported manually, so not synced
    assert setting(db, user_id, 'sync.ing') is None  # not connected
    assert transaction_rows(db) == [
        (ft.open_banking_id('bki', IBAN_A, 'a1'), bank_account, 'income', 1000.0),
        (ft.open_banking_id('bki', IBAN_A, 'a2'), bank_account, 'expense', 25.0),
        ('rev_l1', revolut_account, 'expense', 3.5),
    ]
    assert setting(db, user_id, 'sync.bankinter')['balances'] == [
        {'account_key': IBAN_A, 'amount': '975.00', 'currency': 'EUR'},
    ]
    assert client.get('/sync').status_code == 200  # renders the balance check


def test_sync_all_with_nothing_connected(client):
    assert 'Nothing to sync yet' in page_text(client.post('/sync/all', follow_redirects=True))


EDENRED_NAME = 'Edenred Movimientos Cuenta Restaurante 20260101.xlsx'


def test_upload_saves_into_source_folder_and_imports(client, db, user_id, tmp_path):
    account_id = make_account(db, user_id, 'Edenred')
    save_setting(db, user_id, 'bank_import.edenred_restaurant', {'account_id': account_id})
    path = write_xlsx(tmp_path / EDENRED_NAME, [
        ['Movimientos'],
        ['Fecha', 'Detalle', 'Importe'],
        [datetime(2026, 1, 2, 9, 0), 'RECARGA', 100],
        [datetime(2026, 1, 3, 13, 0), 'Bar Pepe - Madrid', 12.5],
    ])
    with open(path, 'rb') as handle:
        payload = handle.read()

    page = page_text(client.post('/sync/upload/edenred_restaurant', data={
        'file': (io.BytesIO(payload), EDENRED_NAME),
    }, content_type='multipart/form-data', follow_redirects=True))

    assert 'Edenred Restaurante: imported 2 new' in page
    assert folder_files('edenred_restaurant') == [secure_filename(EDENRED_NAME)]
    assert sorted(row[1:] for row in transaction_rows(db)) == [(account_id, 'expense', 12.5), (account_id, 'income', 100.0)]


@pytest.mark.parametrize('source, filename, message', [
    ('b100', 'old.csv', 'Unknown upload source.'),  # archived
    ('myinvestor', 'old.csv', 'Unknown upload source.'),  # archived
    ('revolut', 'r.csv', 'Unknown upload source.'),  # fetched, not uploaded
    ('bankinter', 'b.csv', 'Unknown upload source.'),  # fetched, not uploaded
    ('edenred_restaurant', 'statement.csv', 'Only .xlsx files can be added here.'),
])
def test_upload_rejects_other_sources_and_extensions(client, source, filename, message):
    page = page_text(client.post(f'/sync/upload/{source}', data={
        'file': (io.BytesIO(b'data'), filename),
    }, content_type='multipart/form-data', follow_redirects=True))
    assert message in page
    assert folder_files(source) == []


def test_archived_sources_stay_off_the_sync_page(client, db, user_id):
    sources, _, _ = ft.build_sync_context(db, user_id)
    keys = {source['key'] for source in sources}
    assert {'revolut', 'trade_republic', 'bankinter', 'ing', 'edenred_restaurant'} <= keys
    assert keys.isdisjoint({'b100', 'iberia_cards', 'myinvestor'})

    # ...but their historic exports can still be imported from the Import page.
    make_account(db, user_id)  # the page lists sources once an account exists
    page = page_text(client.get('/import'))
    assert 'Archived sources (3)' in page
    assert all(label in page for label in ('B100', 'Iberia Cards', 'MyInvestor'))


@pytest.mark.parametrize('path', [
    '/sync/all', '/sync/revolut', '/sync/revolut/browser', '/sync/revolut/categories', '/sync/trade_republic/login',
    '/sync/bank/bankinter/connect', '/sync/bank/bankinter', '/sync/callback/manual',
    '/sync/upload/edenred_restaurant',
])
def test_sync_posts_reject_cross_site_requests(client, path):
    assert client.post(path, headers={'Origin': 'https://evil.example'}).status_code == 403
    assert client.post(path, headers={'Referer': 'https://evil.example/page'}).status_code == 403


def test_sync_posts_accept_same_site_requests(client):
    response = client.post('/sync/all', headers={'Origin': 'http://localhost'})
    assert response.status_code == 302


def test_trade_republic_fund_switch_booked_by_hand_is_not_applied_again(db, user_id):
    settings = tr_investment_settings(db, user_id)
    rows = list(csv.DictReader(io.StringIO(tr_switch_csv())))[:2]  # the two purchases
    write_source_file('trade_republic', '2026_10_01_pytr.csv',
                      sync_connectors.rows_to_csv_text(sync_connectors.TRADE_REPUBLIC_CSV_FIELDS, rows))
    import_with_settings(db, user_id, 'trade_republic', settings)

    # The switch, recorded manually (no id) a day off, before the sync handled switches.
    holdings = {row['isin']: row['id'] for row in db.execute('SELECT * FROM investment_holdings')}
    for isin, op_type, quantity, day, new_quantity in (
        (SP500_ISIN, 'sell', 60, '2026-10-04', 40), (WORLD_ISIN, 'buy', 240, '2026-10-05', 260),
    ):
        db.execute(
            '''INSERT INTO investment_operations (user_id, account_id, holding_id, operation_type, quantity,
                   price_per_unit, amount, currency, operation_date)
               VALUES (?, ?, ?, ?, ?, 2, 480, 'EUR', ?)''',
            (user_id, settings['investment_account_id'], holdings[isin], op_type, quantity, day),
        )
        db.execute('UPDATE investment_holdings SET quantity = ? WHERE id = ?', (new_quantity, holdings[isin]))
    db.commit()

    write_source_file('trade_republic', '2026_10_10_pytr.csv', sync_connectors.rows_to_csv_text(
        sync_connectors.TRADE_REPUBLIC_CSV_FIELDS, [
            {**rows[0], 'id_transaction': 'sw_from', 'date': '2026-10-05', 'type': 'SWITCH_OUT', 'amount': '0',
             'symbol': '', 'shares': '60', 'price': '8', 'fee': ''},
            {**rows[1], 'id_transaction': 'sw_to', 'date': '2026-10-05', 'type': 'SWITCH_IN', 'amount': '0',
             'shares': '240.000000', 'price': '2'},
        ]))
    result = import_with_settings(db, user_id, 'trade_republic', settings)
    assert (result['ops_created'], result['ops_unapplied']) == (0, 0)
    assert db.execute("SELECT COUNT(*) FROM investment_operations WHERE id_transaction LIKE 'tr_sw%'").fetchone()[0] == 0
    assert [row[0] for row in db.execute('SELECT quantity FROM investment_holdings ORDER BY id')] == [40.0, 260.0]


def test_trade_republic_standing_order_is_an_outgoing_transfer():
    event = tr_raw_event('so1', 5, 'BANK_TRANSACTION_OUTGOING_SCHEDULED', 'Jane Landlord', [
        {'type': 'table', 'title': 'Übersicht', 'data': [
            {'title': 'Empfänger', 'detail': {'text': 'Jane Landlord', 'type': 'text'}},
            {'title': 'IBAN', 'detail': {'text': IBAN_A, 'type': 'text'}},
            {'title': 'Gesamt', 'detail': {'text': '700,00\xa0€', 'type': 'text'}},
        ]},
    ], subtitle='Gesendet', status='EXECUTED', amount={'value': -700.0, 'currency': 'EUR'})
    csv_out, skipped = sync_connectors.trade_republic_events_to_csv([event])
    [row] = list(csv.DictReader(io.StringIO(csv_out)))

    assert skipped == {}
    assert (row['id_transaction'], row['type'], row['amount'], row['counterparty_name']) == (
        'so1', 'TRANSFER_OUTBOUND', '-700.0', 'Jane Landlord')
    [parsed] = ft.parse_trade_republic_csv(csv_out)['rows']
    assert (parsed['id_transaction'], parsed['amount'], parsed['payee']) == ('tr_so1', Decimal('-700.00'), 'Jane Landlord')


def test_trade_republic_card_funding_is_an_outgoing_transfer_and_unknown_cash_is_named():
    events = [
        tr_raw_event('aft1', 6, 'CARD_AFT', 'Mintos', [], subtitle=None, status='EXECUTED',
                     amount={'value': -1000.0, 'currency': 'EUR'}),
        tr_raw_event('odd1', 7, 'SOMETHING_NEW', 'Shop', [], status='EXECUTED',
                     amount={'value': -12.5, 'currency': 'EUR'}),
    ]
    csv_out, skipped = sync_connectors.trade_republic_events_to_csv(events)
    [row] = list(csv.DictReader(io.StringIO(csv_out)))

    assert (row['id_transaction'], row['type'], row['amount'], row['counterparty_name']) == (
        'aft1', 'TRANSFER_OUTBOUND', '-1000.0', 'Mintos')
    assert skipped == {'unmapped cash event SOMETHING_NEW (-12.50)': 1}


def test_trade_republic_sync_warns_about_skipped_cash_events(client, trade_republic, monkeypatch):
    monkeypatch.setattr(sync_connectors, 'trade_republic_events_to_csv',
                        lambda events: ('', {'unmapped cash event SOMETHING_NEW (-12.50)': 1}))
    page = page_text(client.post('/sync/trade_republic', follow_redirects=True))
    # A warning, not info: money moved that the import left out.
    assert re.search(r'alert-warning[^>]*>\s*Trade Republic: skipped events: '
                     r'1 unmapped cash event SOMETHING_NEW \(-12\.50\)', page)


def test_trade_republic_saveback_reward_is_gross_so_its_tax_is_taken_once(db, user_id):
    event = tr_raw_event('sb1', 1, 'BENEFITS_SAVEBACK_EXECUTION', 'World Index Fund', [
        {'type': 'header', 'title': 'Saveback', 'data': {},
         'action': {'type': 'instrumentDetail', 'payload': WORLD_ISIN}},
        {'title': 'Transaktion', 'data': [
            {'title': 'Anteile', 'detail': {'text': '0,5'}},
            {'title': 'Steuer', 'detail': {'text': '1,90 €'}},
        ]},
    ], subtitle='Saveback', status='EXECUTED', amount={'value': -8.1, 'currency': 'EUR'})
    csv_out, _ = sync_connectors.trade_republic_events_to_csv([event])
    rows = {row['id_transaction']: row for row in csv.DictReader(io.StringIO(csv_out))}

    # Like the official export: the reward is gross, the buy is the net value invested.
    assert (rows['sb1_reward']['amount'], rows['sb1_reward']['tax']) == ('10.0', '-1.9')
    assert (rows['sb1']['type'], rows['sb1']['amount'], rows['sb1']['tax'], rows['sb1']['price']) == (
        'BUY', '-8.1', '', '16.2')

    # On the cash account the reward, its tax and the buy cancel out.
    parsed = ft.parse_trade_republic_csv(csv_out)['rows']
    assert {row['id_transaction']: row['amount'] for row in parsed} == {
        'tr_sb1_reward': Decimal('10.00'), 'tr_sb1_reward_tax': Decimal('-1.90'), 'tr_sb1': Decimal('-8.10')}


# --- automatic sync on opening the app -----------------------------------------

@pytest.fixture
def unattended_runs(db, user_id, monkeypatch):
    """Trade Republic imported once and Bankinter connected, both connectors stubbed."""
    save_setting(db, user_id, 'bank_import.trade_republic', {'account_id': 1})
    save_setting(db, user_id, 'enable_banking.bankinter', CONSENT)
    runs = []
    monkeypatch.setattr(ft, 'sync_trade_republic', lambda *args: runs.append('trade_republic') or [
        ('Trade Republic: imported 2 new', 'success')])
    monkeypatch.setattr(ft, 'sync_open_banking', lambda db, user_id, source: runs.append(source) or [])
    return runs


def test_opening_the_app_syncs_the_unattended_sources_once(client, db, user_id, unattended_runs):
    assert 'id="auto-sync"' in client.get('/dashboard').get_data(as_text=True)

    response = client.post('/sync/auto')
    assert response.get_json() == {'messages': [{'text': 'Trade Republic: imported 2 new', 'category': 'success'}]}
    assert unattended_runs == ['trade_republic', 'bankinter']

    # Not due again for a while: no banner, and a second tab's request does nothing.
    assert 'id="auto-sync"' not in client.get('/dashboard').get_data(as_text=True)
    assert client.post('/sync/auto').get_json() == {'messages': []}
    assert unattended_runs == ['trade_republic', 'bankinter']


def test_auto_sync_skips_a_source_synced_by_hand_recently(client, db, user_id, unattended_runs):
    save_setting(db, user_id, 'sync.trade_republic', {'ran_at': datetime.now().isoformat(timespec='seconds')})
    client.post('/sync/auto')
    assert unattended_runs == ['bankinter']


def test_auto_sync_runs_again_after_the_interval(client, db, user_id, unattended_runs):
    earlier = datetime.now() - ft.AUTO_SYNC_INTERVAL - timedelta(minutes=1)
    save_setting(db, user_id, 'sync.auto', {'last_run': earlier.isoformat(timespec='seconds')})
    assert 'id="auto-sync"' in client.get('/dashboard').get_data(as_text=True)


def test_auto_sync_can_be_turned_off(client, db, user_id, unattended_runs):
    client.post('/sync/auto/settings', data={})
    assert setting(db, user_id, 'sync.auto')['enabled'] is False
    assert 'id="auto-sync"' not in client.get('/dashboard').get_data(as_text=True)
    assert client.post('/sync/auto').get_json() == {'messages': []}
    assert unattended_runs == []


def test_auto_sync_never_runs_in_debug_mode(client, unattended_runs, monkeypatch):
    monkeypatch.setattr(ft.app, 'debug', True)
    assert 'id="auto-sync"' not in client.get('/dashboard').get_data(as_text=True)


def test_auto_sync_needs_a_connected_source(client):
    assert 'id="auto-sync"' not in client.get('/dashboard').get_data(as_text=True)


def edenred_file(name, amount, day, payload=None):
    """An Edenred restaurant export dropped in its folder, newer than anything before it."""
    path = os.path.join(ft.BANK_IMPORT_SOURCES['edenred_restaurant']['folder'], name)
    if payload is None:
        write_xlsx(path, [['Movimientos'], ['Fecha', 'Detalle', 'Importe'],
                          [datetime(2026, 1, day, 13, 0), 'Bar Pepe - Madrid', amount]])
    else:
        with open(path, 'wb') as handle:
            handle.write(payload)
    later = datetime.now().timestamp() + 2
    os.utime(path, (later, later))


def auto_sync_texts(client):
    return [message['text'] for message in client.post('/sync/auto').get_json()['messages']]


def edenred_set_up(db, user_id):
    account_id = make_account(db, user_id, 'Edenred')
    save_setting(db, user_id, 'bank_import.edenred_restaurant', {'account_id': account_id})
    return account_id


def test_new_files_in_an_import_folder_are_imported_on_opening_the_app(client, db, user_id):
    account_id = edenred_set_up(db, user_id)
    edenred_file('Edenred_Movimientos_Cuenta_Restaurante_20260101.xlsx', 12.5, 3)

    assert 'id="auto-sync"' in client.get('/dashboard').get_data(as_text=True)
    assert any('Edenred Restaurante: imported 1 new' in text for text in auto_sync_texts(client))
    assert 'id="auto-sync"' not in client.get('/dashboard').get_data(as_text=True)

    # The next export is imported as soon as it's there, without waiting for the interval.
    edenred_file('Edenred_Movimientos_Cuenta_Restaurante_20310201.xlsx', 7, 4)
    assert 'id="auto-sync"' in client.get('/dashboard').get_data(as_text=True)
    assert any('Edenred Restaurante: imported 1 new' in text for text in auto_sync_texts(client))
    assert db.execute('SELECT COUNT(*) FROM transactions WHERE account_id = ?', (account_id,)).fetchone()[0] == 2


def test_new_files_dont_bring_the_bank_syncs_forward(client, db, user_id, unattended_runs):
    last_run = datetime.now().isoformat(timespec='seconds')
    save_setting(db, user_id, 'sync.auto', {'last_run': last_run})
    edenred_set_up(db, user_id)
    edenred_file('Edenred_Movimientos_Cuenta_Restaurante_20260101.xlsx', 12.5, 3)

    assert any('Edenred Restaurante' in text for text in auto_sync_texts(client))
    # Banks answer few unattended requests a day: they still wait for the interval.
    assert unattended_runs == []
    assert setting(db, user_id, 'sync.auto')['last_run'] == last_run


def test_a_broken_new_file_is_reported_once(client, db, user_id):
    edenred_set_up(db, user_id)
    edenred_file('Edenred_Movimientos_Cuenta_Restaurante_20260101.xlsx', None, 3, payload=b'broken')

    assert any('Could not read' in text for text in auto_sync_texts(client))
    assert 'id="auto-sync"' not in client.get('/dashboard').get_data(as_text=True)


def test_files_of_a_source_never_imported_wait_for_bank_import(client, db, user_id):
    # Mapping the account is done once by hand on the Import page.
    edenred_file('Edenred_Movimientos_Cuenta_Restaurante_20260101.xlsx', 12.5, 3)
    assert 'id="auto-sync"' not in client.get('/dashboard').get_data(as_text=True)


def test_new_mintos_statements_are_pending_once_imported(client, db, user_id):
    save_setting(db, user_id, 'mintos_import', {'account_id': 1, 'holding_id': 1})
    path = os.path.join(ft.MINTOS_FOLDER, 'mintos_statement.xlsx')
    write_xlsx(path, [['Date']])
    assert ('mintos', 'Mintos', 'mintos_statement.xlsx') in ft.folder_imports_pending(db, user_id)
    save_setting(db, user_id, 'files_imported_at.mintos', (datetime.now() + timedelta(seconds=5)).isoformat())
    assert ft.folder_imports_pending(db, user_id) == []


def revolut_usd_fund_csv(with_external_pocket=False):
    """An older USD fund pocket typed SAVINGS: 1000 in, 300 out. Its balance column
    just repeats a deposit and reads 0 after a withdrawal."""
    savings = {'id': 'vault', 'type': 'SAVINGS'}
    current = {'id': 'cur', 'type': 'CURRENT'}
    transactions = [
        revolut_tx('in-c', -100000, 2, id='mv-1', type='TRANSFER', currency='USD', balance=0, account=current,
                   description='To Fondos Monetarios Flexibles'),
        revolut_tx('in-v', 100000, 2, id='mv-1', type='TRANSFER', currency='USD', balance=100000, account=savings,
                   description='To Fondos Monetarios Flexibles'),
        revolut_tx('out-v', -30000, 5, id='mv-2', type='TRANSFER', currency='USD', balance=0, account=savings,
                   description='From Fondos Monetarios Flexibles'),
        revolut_tx('out-c', 30000, 5, id='mv-2', type='TRANSFER', currency='USD', balance=30000, account=current,
                   description='From Fondos Monetarios Flexibles'),
    ]
    if with_external_pocket:
        transactions.append(revolut_tx('ext', 5000, 6, id='mv-3', type='TRANSFER', currency='USD', balance=5000,
                                       account={'id': 'fund', 'type': 'SAVINGS_EXTERNAL'},
                                       description='To Fondos Monetarios Flexibles'))
    text, _ = sync_connectors.revolut_transactions_to_csv(transactions, {})
    return text


def test_a_savings_typed_revolut_fund_pocket_imports_as_the_fund_without_valuations(db, user_id):
    write_source_file('revolut', '2026_03_06_sync.csv', revolut_usd_fund_csv())
    cash_id = make_account(db, user_id, 'Revolut USD', currency='USD')
    funds_id = make_investment_account(db, user_id, 'Funds')
    result = import_with_settings(db, user_id, 'revolut', {
        'currency_accounts': {'USD': cash_id}, 'enabled_currencies': ['USD'],
        'create_investments': True, 'investment_account_id': funds_id,
    })
    assert (result['ops_created'], result['holdings_created']) == (2, 1)
    # Only the current-account legs stay cash.
    assert [row[0] for row in transaction_rows(db)] == ['rev_in-c', 'rev_out-c']
    holding = db.execute("SELECT * FROM investment_holdings WHERE asset_name = 'Fondos Monetarios Flexibles USD'"
                         ).fetchone()
    assert (holding['avg_cost'], holding['current_price']) == (700, 700)
    assert db.execute('SELECT COUNT(*) FROM investment_valuations').fetchone()[0] == 0


def test_a_savings_vault_stays_cash_next_to_a_savings_external_fund(db, user_id):
    parsed = ft.parse_revolut_csv(revolut_usd_fund_csv(with_external_pocket=True))
    assert [row['id_transaction'] for row in parsed['investment_rows']] == ['rev_ext']


# --- Revolut bank feed (Enable Banking) ----------------------------------------

def revolut_bank_csv(*transactions):
    return open_banking_csv((eb_account('uid-a', IBAN_A), list(transactions)))


def fund_transfer(ref, amount, indicator, day, text):
    return eb_transaction(ref, amount, indicator, booking_date=f'2026-03-{day:02d}', remittance_information=[text])


def revolut_bank_settings(cash_id, funds_id=None):
    settings = {
        'currency_accounts': {f'{IBAN_A} EUR': cash_id}, 'enabled_currencies': [f'{IBAN_A} EUR'],
        'transfer_patterns': list(ft.BANK_IMPORT_SOURCES['revolut_bank']['default_transfer_patterns']),
    }
    if funds_id:
        settings.update(create_investments=True, investment_account_id=funds_id)
    return settings


def test_revolut_bank_feed_books_fund_transfers_as_fund_moves(db, user_id):
    write_source_file('revolut_bank', '2026_03_10_api.csv', revolut_bank_csv(
        fund_transfer('t1', '25.00', 'DBIT', 2, 'Coffee shop'),
        fund_transfer('t2', '100.00', 'DBIT', 3, 'To Fondos Monetarios Flexibles'),
        fund_transfer('t3', '40.00', 'CRDT', 4, 'From Fondos Monetarios Flexibles'),
    ))
    cash_id = make_account(db, user_id, 'Revolut EUR')
    funds_id = make_investment_account(db, user_id, 'Funds')
    result = import_with_settings(db, user_id, 'revolut_bank', revolut_bank_settings(cash_id, funds_id))

    assert (result['imported'], result['ops_created'], result['holdings_created']) == (3, 2, 1)
    assert sorted((row[2], row[3]) for row in transaction_rows(db)) == [
        ('expense', 25.0), ('transfer', -100.0), ('transfer', 40.0)]
    holding = db.execute("SELECT * FROM investment_holdings WHERE asset_name = 'Fondos Monetarios Flexibles EUR'"
                         ).fetchone()
    assert (holding['avg_cost'], holding['current_price']) == (60, 60)


def test_revolut_bank_feed_takes_over_from_the_wallet_sync_on_its_newest_day(db, user_id):
    cash_id = make_account(db, user_id, 'Revolut EUR')
    wallet_settings = {'currency_accounts': {'EUR': cash_id}, 'enabled_currencies': ['EUR']}
    write_source_file('revolut', '2026_03_05_sync.csv', sync_connectors.revolut_transactions_to_csv(
        [revolut_tx('l1', -350, 2), revolut_tx('l2', -1000, 5)], {})[0])
    import_with_settings(db, user_id, 'revolut', dict(wallet_settings))
    save_setting(db, user_id, 'enable_banking.revolut_bank', CONSENT)

    write_source_file('revolut_bank', '2026_03_07_api.csv', revolut_bank_csv(
        fund_transfer('b0', '1.00', 'DBIT', 1, 'Before the cut-over'),
        fund_transfer('b1', '10.00', 'DBIT', 5, 'Shop l2'),  # the wallet sync booked it
        fund_transfer('b2', '7.00', 'DBIT', 5, 'Later that day'),
        fund_transfer('b3', '2.00', 'DBIT', 6, 'Next day'),
    ))
    settings = revolut_bank_settings(cash_id)
    import_with_settings(db, user_id, 'revolut_bank', settings)
    assert setting(db, user_id, 'bank_import.revolut_bank')['from_date'] == '2026-03-05'
    rows = transaction_rows(db)
    assert [row[0][:4] for row in rows].count('rvb_') == 2
    assert sorted(row[3] for row in rows) == [2.0, 3.5, 7.0, 10.0]

    # A later wallet sync no longer books cash from the cut-over on.
    write_source_file('revolut', '2026_03_07_sync.csv', sync_connectors.revolut_transactions_to_csv(
        [revolut_tx('l3', -200, 6)], {})[0])
    import_with_settings(db, user_id, 'revolut', dict(wallet_settings))
    assert len(transaction_rows(db)) == 4


def test_a_fund_move_from_both_revolut_feeds_is_booked_once(db, user_id):
    cash_id = make_account(db, user_id, 'Revolut EUR')
    funds_id = make_investment_account(db, user_id, 'Funds')
    write_source_file('revolut', '2026_03_06_sync.csv', revolut_fund_csv())
    import_with_settings(db, user_id, 'revolut', {
        'currency_accounts': {'EUR': cash_id}, 'enabled_currencies': ['EUR'],
        'create_investments': True, 'investment_account_id': funds_id,
    })
    save_setting(db, user_id, 'enable_banking.revolut_bank', CONSENT)

    # The bank feed starts on the wallet sync's newest day (the 5th): its 500 into
    # the fund was booked from the pocket already; the 30 on the 8th is new.
    write_source_file('revolut_bank', '2026_03_09_api.csv', revolut_bank_csv(
        fund_transfer('f1', '90.00', 'CRDT', 2, 'From Fondos Monetarios Flexibles'),
        fund_transfer('f2', '500.00', 'DBIT', 5, 'To Fondos Monetarios Flexibles'),
        fund_transfer('f3', '30.00', 'DBIT', 8, 'To Fondos Monetarios Flexibles'),
    ))
    result = import_with_settings(db, user_id, 'revolut_bank', revolut_bank_settings(cash_id, funds_id))
    assert (result['ops_created'], result['ops_skipped']) == (1, 1)

    # The next wallet sync brings the pocket's leg of that 30 (a day later) and its
    # balance: the move isn't booked again, the value is.
    fund = {'id': 'fund', 'type': 'SAVINGS_EXTERNAL'}
    write_source_file('revolut', '2026_03_10_sync.csv', sync_connectors.revolut_transactions_to_csv([
        revolut_tx('in2-f', 3000, 9, id='mv-3', type='TRANSFER', balance=244200, account=fund,
                   description='To Fondos Monetarios Flexibles', category='transfers'),
    ], {})[0])
    import_with_settings(db, user_id, 'revolut', {
        'currency_accounts': {'EUR': cash_id}, 'enabled_currencies': ['EUR'],
        'create_investments': True, 'investment_account_id': funds_id,
    })
    ops = [(row['operation_type'], row['amount']) for row in db.execute(
        'SELECT * FROM investment_operations ORDER BY operation_date, id')]
    assert ops == [('deposit', 2000.0), ('withdrawal', 90.0), ('deposit', 500.0), ('deposit', 30.0)]
    holding = db.execute("SELECT * FROM investment_holdings WHERE asset_name = 'Fondos Monetarios Flexibles EUR'"
                         ).fetchone()
    assert (holding['avg_cost'], holding['current_price']) == (2440, 2442)


def test_the_wallet_sync_categorizes_the_revolut_bank_feed(db, user_id):
    def category(name, category_type):
        return db.execute('INSERT INTO categories (user_id, name, category_type) VALUES (?, ?, ?)',
                          (user_id, name, category_type)).lastrowid
    groceries, restaurants, shopping = (category('Alimentación', 'expense'), category('Restaurantes', 'expense'),
                                        category('Compras', 'expense'))
    category('Transferencias', 'transfer')
    cash_id = make_account(db, user_id, 'Revolut EUR')
    wallet_settings = {'currency_accounts': {'EUR': cash_id}, 'enabled_currencies': ['EUR']}
    write_source_file('revolut', '2026_03_02_sync.csv', sync_connectors.revolut_transactions_to_csv(
        [revolut_tx('l1', -350, 2)], {})[0])
    import_with_settings(db, user_id, 'revolut', dict(wallet_settings))
    save_setting(db, user_id, 'enable_banking.revolut_bank', CONSENT)

    write_source_file('revolut_bank', '2026_03_06_api.csv', revolut_bank_csv(
        fund_transfer('b1', '10.00', 'DBIT', 3, 'Coffee Place'),
        fund_transfer('b2', '10.00', 'DBIT', 3, 'Bakery Lane'),
        fund_transfer('b3', '5.00', 'CRDT', 4, 'From a friend'),
        fund_transfer('b4', '7.00', 'DBIT', 4, 'Shop'),
    ))
    import_with_settings(db, user_id, 'revolut_bank', revolut_bank_settings(cash_id))
    db.execute("UPDATE transactions SET category_id = ? WHERE id_transaction LIKE 'rvb%b4'", (groceries,))

    # The wallet books the same moves a day later, with Revolut's categories.
    write_source_file('revolut', '2026_03_06_sync.csv', sync_connectors.revolut_transactions_to_csv([
        revolut_tx('w1', -1000, 4, description='Bakery Lane', category='groceries'),
        revolut_tx('w2', -1000, 4, description='Coffee Place', category='restaurants'),
        revolut_tx('w3', 500, 5, type='TRANSFER', description='From a friend', category='transfers'),
        revolut_tx('w4', -700, 5, category='shopping'),
    ], {})[0])
    result = import_with_settings(db, user_id, 'revolut', dict(wallet_settings))

    assert result['bank_feed_categorized'] == 2
    by_text = {row['description']: row['category_id'] for row in db.execute(
        "SELECT description, category_id FROM transactions WHERE id_transaction LIKE 'rvb%'")}
    # A category of another type (transfers on an income) and one set by hand stay as they are.
    assert by_text == {'Coffee Place': restaurants, 'Bakery Lane': groceries, 'From a friend': None,
                       'Shop': groceries}
    assert shopping not in by_text.values()
    assert len(transaction_rows(db)) == 5


def test_a_bank_connection_without_accounts_is_not_kept(client, db, user_id, enable_banking, monkeypatch):
    # Restricted mode: the bank's accounts weren't linked to the app in the Control Panel.
    monkeypatch.setattr(enable_banking, 'create_session', lambda code: {**CONSENT, 'accounts': []})
    client.post('/sync/bank/revolut_bank/connect')
    [authorization] = enable_banking.authorizations
    assert authorization['aspsp'] == {'name': 'Revolut', 'country': 'ES'}

    page = page_text(client.get(f"/sync/callback?code=good-code&state={authorization['state']}", follow_redirects=True))
    assert 'Revolut (bank feed): the bank shared no accounts' in page
    assert setting(db, user_id, 'enable_banking.revolut_bank') is None


def test_revolut_bank_feed_tells_currency_accounts_with_one_iban_apart(db, user_id):
    # Every Revolut currency account has the same IBAN, and both legs of an
    # exchange the same entry reference.
    gbp_account = {'uid': 'uid-g', 'iban': IBAN_A, 'currency': 'GBP'}
    exchange_gbp = eb_transaction('x1', '86.00', 'CRDT', booking_date='2026-03-02')
    exchange_gbp['transaction_amount']['currency'] = 'GBP'
    write_source_file('revolut_bank', '2026_03_10_api.csv', open_banking_csv(
        (eb_account('uid-a', IBAN_A), [eb_transaction('x1', '100.00', 'DBIT', booking_date='2026-03-02')]),
        (gbp_account, [exchange_gbp]),
    ))
    eur_id = make_account(db, user_id, 'Revolut EUR')
    gbp_id = make_account(db, user_id, 'Revolut GBP', currency='GBP')
    import_with_settings(db, user_id, 'revolut_bank', {
        'currency_accounts': {f'{IBAN_A} EUR': eur_id, f'{IBAN_A} GBP': gbp_id},
        'enabled_currencies': [f'{IBAN_A} EUR', f'{IBAN_A} GBP'],
    })
    assert sorted((row[1], row[3]) for row in transaction_rows(db)) == [(eur_id, 100.0), (gbp_id, 86.0)]


# --- Revolut: one session, every pocket ------------------------------------------

REVOLUT_EUR_SETTINGS = {'enabled_currencies': ['EUR']}
MONTH_BACK = timedelta(days=ft.SYNC_FETCH_OVERLAP_DAYS)
FIRST_FETCH = timedelta(days=ft.REVOLUT_FIRST_FETCH_DAYS)


def revolut_card_repayment(day=27):
    return [
        revolut_tx('pay', -2331, day, id='rep-1', type='TRANSFER', description='To EUR', category='transfers',
                   account={'id': 'cur', 'type': 'CURRENT'}),
        revolut_tx('card', 2331, day, id='rep-1', type='TRANSFER', description='From EUR', category='transfers',
                   account={'id': 'cred', 'type': 'CREDIT'}),
    ]


def test_parse_revolut_csv_names_the_pockets_fetched_on_their_own():
    text, _ = sync_connectors.revolut_transactions_to_csv(revolut_card_repayment(), {})
    assert ft.parse_revolut_csv(text)['pockets'] == {'cred': {'kind': 'credit', 'currency': 'EUR'}}
    assert ft.parse_revolut_csv(revolut_fund_csv())['pockets'] == {
        'fund': {'kind': 'fund', 'currency': 'EUR', 'last_date': '2026-03-05'}}
    # The older USD fund typed SAVINGS is a fund pocket; an ordinary vault is not named.
    assert ft.parse_revolut_csv(revolut_usd_fund_csv())['pockets'] == {
        'vault': {'kind': 'fund', 'currency': 'USD', 'last_date': '2026-03-05'}}
    assert list(ft.parse_revolut_csv(revolut_usd_fund_csv(with_external_pocket=True))['pockets']) == ['fund']


def test_one_revolut_session_fetches_the_wallet_and_every_pocket(client, db, user_id, revolut):
    today = date.today()
    account_id = make_account(db, user_id, 'Revolut EUR')
    save_setting(db, user_id, 'bank_import.revolut',
                 {'currency_accounts': {'EUR': account_id}, **REVOLUT_EUR_SETTINGS})
    # Fetched by earlier syncs: the EUR fund pocket and a card repayment.
    card_text, _ = sync_connectors.revolut_transactions_to_csv(revolut_card_repayment(), {})
    write_source_file('revolut', '2026_03_06_sync.csv', revolut_fund_csv())
    write_source_file('revolut', '2026_03_28_sync.csv', card_text)
    # The wallet endpoint names a fund the files don't know, the current account and a vault.
    revolut.wallet = {'wallet_id': 'w-9', 'pockets': [
        {'id': 'cur', 'type': 'CURRENT', 'currency': 'EUR', 'balance': 125000},
        {'id': 'gbp-fund', 'type': 'SAVINGS_EXTERNAL', 'currency': 'GBP', 'balance': 30000},
        {'id': 'vault', 'type': 'SAVINGS', 'currency': 'EUR', 'balance': 0},
        {'id': 'coin', 'type': 'CURRENT', 'currency': 'FLR', 'balance': 777000000000},
    ]}
    revolut.transactions = [revolut_tx('w1', -350, 2, account={'id': 'cur', 'type': 'CURRENT'})]
    revolut.pockets = {
        'cred': [revolut_tx('p1', -1500, 3, account={'id': 'cred', 'type': 'CREDIT'}),
                 revolut_tx('card', 2331, 27, id='rep-1', type='TRANSFER', account={'id': 'cred', 'type': 'CREDIT'})],
        'gbp-fund': [revolut_tx('g1', 5000, 4, type='TRANSFER', currency='GBP', balance=5000,
                                account={'id': 'gbp-fund', 'type': 'SAVINGS_EXTERNAL'})],
    }

    page = page_text(client.post('/sync/revolut', data={'curl': REVOLUT_CURL}, follow_redirects=True))

    # The wallet of the pasted request, then each pocket: the card from the start (the
    # files only hold its repayments), the fund on file from its newest day there, the
    # new fund from the start. The current account and the vault are the wallet feed's:
    # their own feeds reach back to moves the app holds in another form.
    assert fetched_scopes(revolut) == [
        ('w-1', today - FIRST_FETCH),
        ('cred', today - FIRST_FETCH),
        ('fund', date(2026, 3, 5) - MONTH_BACK),
        ('gbp-fund', today - FIRST_FETCH),
    ]
    assert 'Revolut: fetched the wallet and 3 pockets on their own (credit card, EUR fund, GBP fund).' in page
    assert 'Revolut credit card: 2 rows fetched but not booked. Pick a credit card account' in page
    # Everything lands in one new file; the card's rows are in it but not imported yet.
    assert len(folder_files('revolut')) == 3
    with open(os.path.join(ft.BANK_IMPORT_SOURCES['revolut']['folder'], folder_files('revolut')[-1])) as handle:
        assert {row['legId'] for row in csv.DictReader(handle)} == {'w1', 'p1', 'card', 'g1'}
    assert 'rev_p1' not in [row[0] for row in transaction_rows(db)]

    scopes = setting(db, user_id, 'revolut.scopes')
    assert (scopes['wallet_id'], scopes['wallet_synced']) == ('w-1', today.isoformat())
    assert scopes['pockets'] == {
        'cred': {'synced': today.isoformat(), 'kind': 'credit', 'currency': 'EUR'},
        'fund': {'synced': today.isoformat(), 'kind': 'fund', 'currency': 'EUR'},
        'gbp-fund': {'synced': today.isoformat(), 'kind': 'fund', 'currency': 'GBP'},
    }
    status = setting(db, user_id, 'sync.revolut')
    assert status['pocket_ids_from'] == {'files': 2, 'wallet': 1}
    assert (status['wallet_endpoint'], status['card_types']) == (True, {'CARD_PAYMENT': 1, 'TRANSFER': 1})
    # What Revolut says every pocket holds is kept and shown, vaults included.
    assert status['pocket_balances'] == [
        {'type': 'CURRENT', 'currency': 'EUR', 'balance': 125000},
        {'type': 'SAVINGS_EXTERNAL', 'currency': 'GBP', 'balance': 30000},
        {'type': 'SAVINGS', 'currency': 'EUR', 'balance': 0},
        {'type': 'CURRENT', 'currency': 'FLR', 'balance': 777000000000},
    ]
    sync_page = page_text(client.get('/sync'))
    assert 'savings external £300.00' in sync_page
    # A crypto pocket is counted in its own units: named, not shown as money.
    assert 'Also holding (not tracked here): FLR.' in sync_page and '777' not in sync_page

    # The next sync asks every scope for a month, even with no wallet endpoint.
    revolut.calls.clear()
    revolut.wallet = None
    client.post('/sync/revolut', data={'curl': REVOLUT_CURL})
    assert fetched_scopes(revolut) == [
        (scope, today - MONTH_BACK) for scope in ('w-1', 'cred', 'fund', 'gbp-fund')]


def revolut_fund_feed_csv():
    """A fund pocket as its own feed lists it: 300.00 put in, then each day's return
    as a row of its own, the balance running along."""
    fund = {'id': 'fund', 'type': 'SAVINGS_EXTERNAL'}
    text, _ = sync_connectors.revolut_transactions_to_csv([
        revolut_tx('in-c', -30000, 2, id='mv-1', type='TRANSFER', account={'id': 'cur', 'type': 'CURRENT'},
                   description='To Fondos Monetarios Flexibles', category='transfers'),
        revolut_tx('in-f', 30000, 2, id='mv-1', type='TRANSFER', balance=30000, account=fund,
                   description='To Fondos Monetarios Flexibles', category='transfers'),
        revolut_tx('r1', 5, 3, type='TRANSFER', balance=30005, account=fund,
                   description='Interest earned - Fondos Monetarios Flexibles', category='investment'),
        revolut_tx('r2', 6, 4, type='TRANSFER', balance=30011, account=fund,
                   description='Interest earned - Fondos Monetarios Flexibles', category='investment'),
    ], {})
    return text


def test_a_revolut_fund_daily_return_moves_the_value_not_the_money_put_in(db, user_id):
    write_source_file('revolut', '2026_03_06_sync.csv', revolut_fund_feed_csv())
    cash_id = make_account(db, user_id, 'Revolut EUR')
    settings = {'currency_accounts': {'EUR': cash_id}, 'enabled_currencies': ['EUR'],
                'create_investments': True, 'investment_account_id': make_investment_account(db, user_id, 'Funds')}
    plan = ft.build_bank_import_plan(db, user_id, 'revolut', dict(settings))
    assert (plan['investment_plan']['new_count'], plan['investment_plan']['existing_count']) == (1, 0)

    result = import_with_settings(db, user_id, 'revolut', dict(settings))

    assert (result['ops_created'], result['ops_skipped']) == (1, 0)
    assert [(row['operation_type'], row['amount']) for row in db.execute('SELECT * FROM investment_operations')] == [
        ('deposit', 300.0)]
    holding = db.execute("SELECT * FROM investment_holdings WHERE asset_name = 'Fondos Monetarios Flexibles EUR'"
                         ).fetchone()
    assert (holding['avg_cost'], holding['current_price']) == (300, 300.11)
    assert [(row['valuation_date'], row['total_value'], row['return_amount']) for row in db.execute(
        'SELECT * FROM investment_valuations ORDER BY valuation_date')] == [
        ('2026-03-02', 300.0, 0.0), ('2026-03-03', 300.05, 0.05), ('2026-03-04', 300.11, 0.06)]
    # Only the current-account leg is cash.
    assert transaction_rows(db) == [('rev_in-c', cash_id, 'transfer', -300.0)]

    again = import_with_settings(db, user_id, 'revolut', dict(settings))
    assert (again['ops_created'], again['ops_skipped']) == (0, 1)
    assert db.execute('SELECT COUNT(*) FROM investment_valuations').fetchone()[0] == 3


def test_an_old_revolut_fund_pocket_stays_the_fund_next_to_a_pocket_of_returns(db, user_id):
    # The USD fund: its moves are in the older SAVINGS pocket, and a newer
    # SAVINGS_EXTERNAL pocket only lists each day's return, with the fund's balance.
    returns = {'id': 'usd-ext', 'type': 'SAVINGS_EXTERNAL'}
    old_pocket = list(csv.DictReader(io.StringIO(revolut_usd_fund_csv())))
    return_rows = list(csv.DictReader(io.StringIO(sync_connectors.revolut_transactions_to_csv([
        revolut_tx('ret-1', 54, 6, type='TRANSFER', currency='USD', balance=75054, account=returns,
                   description='Interest earned - Fondos Monetarios Flexibles'),
    ], {})[0])))
    write_source_file('revolut', '2026_03_06_sync.csv',
                      sync_connectors.rows_to_csv_text(sync_connectors.REVOLUT_CSV_FIELDS, old_pocket + return_rows))
    cash_id = make_account(db, user_id, 'Revolut USD', currency='USD')
    result = import_with_settings(db, user_id, 'revolut', {
        'currency_accounts': {'USD': cash_id}, 'enabled_currencies': ['USD'],
        'create_investments': True, 'investment_account_id': make_investment_account(db, user_id, 'Funds'),
    })
    assert result['ops_created'] == 2
    assert [row[0] for row in transaction_rows(db)] == ['rev_in-c', 'rev_out-c']
    holding = db.execute("SELECT * FROM investment_holdings WHERE asset_name = 'Fondos Monetarios Flexibles USD'"
                         ).fetchone()
    # 1000 in, 300 out; the return pocket's balance values it.
    assert (holding['avg_cost'], holding['current_price']) == (700, 750.54)


def test_revolut_prefunding_wallet_rows_are_neither_cash_nor_fund_moves():
    vault = {'id': 'vault', 'type': 'SAVINGS'}
    text, _ = sync_connectors.revolut_transactions_to_csv([
        revolut_tx('sale', 250000, 2, type='TRANSFER', account=vault,
                   description='Savings vault withdrawal from prefunding wallet'),
        revolut_tx('buy', -1500, 3, type='TRANSFER', account=vault,
                   description='Savings vault topup prefunding wallet'),
        revolut_tx('out-v', -250000, 2, id='mv-1', type='TRANSFER', account=vault, description='From vault'),
        revolut_tx('out-c', 250000, 2, id='mv-1', type='TRANSFER', account={'id': 'cur', 'type': 'CURRENT'},
                   description='From vault'),
    ], {})
    parsed = ft.parse_revolut_csv(text)
    assert parsed['skipped'] == {'FUND_INTERNAL': 2}
    assert [row['id_transaction'] for row in parsed['rows']] == ['rev_out-v', 'rev_out-c']
    assert parsed['investment_rows'] == []


def test_the_last_revolut_sync_stays_on_the_page(client, db, user_id, revolut, monkeypatch):
    # The login window keeps the request open for minutes: a page left meanwhile
    # never shows the flashed messages, so they are kept with the sync.
    account_id = make_account(db, user_id, 'Revolut EUR')
    save_setting(db, user_id, 'bank_import.revolut',
                 {'currency_accounts': {'EUR': account_id}, **REVOLUT_EUR_SETTINGS})
    revolut.transactions = [revolut_tx('l1', -350, 2)]
    client.post('/sync/revolut/browser')
    client.get('/sync')  # shows and uses up the flashed messages
    page = page_text(client.get('/sync'))
    assert 'Last Revolut sync' in page and 'Revolut: imported 1 new, updated 0 existing' in page

    def closed(profile_dir, known_wallet_id=''):
        raise SyncError('The Revolut window was closed before the sync could start; nothing was fetched.')

    monkeypatch.setattr(sync_connectors, 'capture_revolut_session', closed)
    client.post('/sync/revolut/browser')
    client.get('/sync')
    assert 'The Revolut window was closed before the sync could start' in page_text(client.get('/sync'))


def test_a_revolut_pocket_that_fails_is_skipped_but_an_expired_session_stops_the_sync(client, db, user_id, revolut):
    save_setting(db, user_id, 'revolut.scopes', {'wallet_id': 'w-1', 'wallet_synced': '2026-03-01', 'pockets': {
        'gone': {'kind': 'fund', 'currency': 'USD', 'synced': '2026-03-01'},
        'kept': {'kind': 'fund', 'currency': 'GBP', 'synced': '2026-03-01'},
    }})
    revolut.errors['gone'] = SyncError('Revolut returned an error: no such pocket')

    page = page_text(client.post('/sync/revolut', data={'curl': REVOLUT_CURL}, follow_redirects=True))
    assert 'Revolut: the USD fund was not fetched (Revolut returned an error: no such pocket)' in page
    scopes = setting(db, user_id, 'revolut.scopes')
    # The failed pocket keeps its date and is tried again next time.
    assert scopes['pockets']['gone']['synced'] == '2026-03-01'
    assert scopes['pockets']['kept']['synced'] == date.today().isoformat()
    assert len(folder_files('revolut')) == 1

    save_setting(db, user_id, 'revolut.scopes', {**scopes, 'wallet_synced': '2026-03-01'})
    revolut.errors['gone'] = SyncError('The Revolut session expired.', action='login')
    page = page_text(client.post('/sync/revolut', data={'curl': REVOLUT_CURL}, follow_redirects=True))
    assert 'Revolut: The Revolut session expired.' in page
    assert setting(db, user_id, 'revolut.scopes')['wallet_synced'] == '2026-03-01'


def test_a_cURL_of_a_fund_page_alone_fetches_that_pocket(client, db, user_id, revolut):
    curl = REVOLUT_CURL.replace('walletId=w-1', 'internalPocketId=usd-fund')
    client.post('/sync/revolut', data={'curl': curl})
    assert fetched_scopes(revolut) == [('usd-fund', date.today() - FIRST_FETCH)]
    scopes = setting(db, user_id, 'revolut.scopes')
    assert (scopes['wallet_id'], list(scopes['pockets'])) == ('', ['usd-fund'])

    # Once a wallet request was pasted, its id is kept: a fund page's cURL then syncs everything.
    client.post('/sync/revolut', data={'curl': REVOLUT_CURL})
    revolut.calls.clear()
    client.post('/sync/revolut', data={'curl': curl})
    assert [scope for scope, _ in fetched_scopes(revolut)] == ['w-1', 'usd-fund']


def test_revolut_login_window_syncs_without_a_paste(client, db, user_id, revolut):
    account_id = make_account(db, user_id, 'Revolut EUR')
    save_setting(db, user_id, 'bank_import.revolut',
                 {'currency_accounts': {'EUR': account_id}, **REVOLUT_EUR_SETTINGS})
    revolut.transactions = [revolut_tx('l1', -350, 2)]
    revolut.wallet = {'wallet_id': 'w-1', 'pockets': [
        {'id': 'usd-fund', 'type': 'SAVINGS_EXTERNAL', 'currency': 'USD', 'balance': 500000}]}
    revolut.paths = ['/api/retail/user/current/wallet', '/api/retail/pockets/{id}']

    assert 'Log in and sync' in page_text(client.get('/sync'))
    page = page_text(client.post('/sync/revolut/browser', follow_redirects=True))

    assert 'Revolut: imported 1 new, updated 0 existing' in page
    assert revolut.windows == [{'profile_dir': ft.REVOLUT_PROFILE_DIR, 'known_wallet_id': ''}]
    # The pocket the page itself asked for (the current account's) is not fetched on its own.
    assert [scope for scope, _ in fetched_scopes(revolut)] == ['w-1', 'usd-fund']
    status = setting(db, user_id, 'sync.revolut')
    assert status['pocket_ids_from'] == {'wallet': 1}
    assert status['paths'] == revolut.paths
    # Shown on the page, so a first run tells what Revolut's page asked for.
    assert '/api/retail/pockets/{id}' in page
    # The session itself is nowhere in what was kept.
    assert 'token=secret' not in str(status) + str(setting(db, user_id, 'revolut.scopes'))

    # The wallet id found once is offered to the next window.
    client.post('/sync/revolut/browser')
    assert revolut.windows[-1]['known_wallet_id'] == 'w-1'


def test_sync_all_opens_the_revolut_window_only_when_asked(client, revolut):
    client.post('/sync/all')
    assert revolut.windows == []
    client.post('/sync/all', data={'revolut_window': '1'})
    assert len(revolut.windows) == 1
    # A pasted cURL is used instead of opening a window.
    client.post('/sync/all', data={'revolut_window': '1', 'curl': REVOLUT_CURL})
    assert len(revolut.windows) == 1


def test_without_playwright_only_the_curl_is_offered(client, revolut, monkeypatch):
    monkeypatch.setattr(ft, 'revolut_browser_available', lambda: False)
    page = page_text(client.get('/sync'))
    assert 'Log in and sync' not in page and 'Revolut session (cURL)' in page
    page = page_text(client.post('/sync/revolut/browser', follow_redirects=True))
    assert 'The Revolut login window is not available here.' in page
    client.post('/sync/all', data={'revolut_window': '1'})
    assert revolut.windows == []


def test_a_closed_revolut_window_is_reported(client, monkeypatch):
    def closed(profile_dir, known_wallet_id=''):
        raise SyncError('The Revolut window was closed before the sync could start; nothing was fetched.')

    monkeypatch.setattr(sync_connectors, 'capture_revolut_session', closed)
    page = page_text(client.post('/sync/revolut/browser', follow_redirects=True))
    assert 'Revolut: The Revolut window was closed before the sync could start' in page


def test_revolut_names_the_custom_categories_not_named_by_hand(client, db, user_id, revolut):
    account_id = make_account(db, user_id, 'Revolut EUR')
    save_setting(db, user_id, 'bank_import.revolut',
                 {'currency_accounts': {'EUR': account_id}, **REVOLUT_EUR_SETTINGS})
    save_setting(db, user_id, 'revolut.custom_categories', {CUSTOM_CATEGORY: 'Coffee'})
    revolut.categories = {CUSTOM_CATEGORY: 'Revolut says cafes', UNNAMED_CATEGORY: 'Pets'}
    revolut.transactions = [revolut_tx('l1', -350, 2, category=CUSTOM_CATEGORY),
                            revolut_tx('l2', -900, 3, category=UNNAMED_CATEGORY.upper())]

    page = page_text(client.post('/sync/revolut', data={'curl': REVOLUT_CURL}, follow_redirects=True))

    assert 'Revolut: named 1 custom category from Revolut (Pets).' in page
    assert 'without a name' not in page
    assert setting(db, user_id, 'revolut.custom_categories') == {CUSTOM_CATEGORY: 'Coffee', UNNAMED_CATEGORY: 'Pets'}
    with open(os.path.join(ft.BANK_IMPORT_SOURCES['revolut']['folder'], folder_files('revolut')[-1])) as handle:
        assert [row['category'] for row in csv.DictReader(handle)] == ['Coffee', 'Pets']


class RevolutAnswer:
    """A requests response carrying JSON, as read_response_body reads it."""

    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self.body = payload if isinstance(payload, bytes) else ft.json.dumps(payload).encode()

    def iter_content(self, chunk_size):
        yield self.body

    def close(self):
        pass


REVOLUT_SESSION = {'headers': {'accept': 'application/json'}, 'cookie': 'token=secret', 'device_id': 'device-1',
                   'wallet_id': 'w-1', 'pocket_id': ''}


def test_a_revolut_month_with_more_rows_than_a_page_is_fetched_whole(monkeypatch):
    monkeypatch.setattr(sync_connectors, 'REVOLUT_PAGE_SIZE', 2)
    month_start = int(datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()) * 1000
    rows = [{'legId': name, 'startedDate': month_start + offset}
            for name, offset in (('r1', 4000), ('r2', 3000), ('r3', 2000))]
    asked = []

    def fake_get(url, params, **kwargs):
        asked.append(params['to'])
        # The newest `count` rows up to `to`, as Revolut answers.
        return RevolutAnswer([row for row in rows if row['startedDate'] <= params['to']][:params['count']])

    monkeypatch.setattr(sync_connectors.requests, 'get', fake_get)
    fetched = sync_connectors.fetch_revolut_transactions(REVOLUT_SESSION, date.today().replace(day=1))

    assert sorted(row['legId'] for row in fetched) == ['r1', 'r2', 'r3']
    assert asked[1:] == [month_start + 3000, month_start + 2000]


def test_a_full_revolut_page_that_brings_nothing_older_ends_the_month(monkeypatch):
    monkeypatch.setattr(sync_connectors, 'REVOLUT_PAGE_SIZE', 2)
    stamp = int(datetime.now().timestamp()) * 1000
    calls = []

    def fake_get(url, params, **kwargs):
        calls.append(params)
        return RevolutAnswer([{'legId': 'a', 'startedDate': stamp}, {'legId': 'b', 'startedDate': stamp}])

    monkeypatch.setattr(sync_connectors.requests, 'get', fake_get)
    assert len(sync_connectors.fetch_revolut_transactions(REVOLUT_SESSION, date.today())) == 2
    assert len(calls) == 2  # asked once more up to that moment, then stopped


def test_revolut_rows_from_before_the_asked_date_are_dropped(monkeypatch):
    # A quiet pocket answers with its newest rows however old: a sync must not
    # bring history from before what the app already holds.
    since = date.today() - timedelta(days=10)
    old = int(datetime(since.year, since.month, since.day).timestamp()) * 1000 - 1
    rows = [{'legId': 'old', 'completedDate': old, 'startedDate': old + 5000},
            {'legId': 'edge', 'completedDate': old + 1},
            {'legId': 'new', 'startedDate': old + 86_400_000},
            {'legId': 'undated'}]
    monkeypatch.setattr(sync_connectors.requests, 'get', lambda *a, **k: RevolutAnswer(rows))
    fetched = sync_connectors.fetch_revolut_transactions(REVOLUT_SESSION, since)
    assert sorted(row['legId'] for row in fetched) == ['edge', 'new', 'undated']


def test_fetch_revolut_wallet_reads_the_pockets_and_never_fails(monkeypatch):
    calls = []
    answers = [
        RevolutAnswer({'id': 'w-9', 'pockets': [
            {'id': 'p1', 'type': 'savings_external', 'currency': 'usd', 'balance': 12345, 'state': 'ACTIVE'},
            {'type': 'CURRENT'}, 'junk',
        ]}),
        RevolutAnswer([{'legId': 'not a wallet'}]),
        RevolutAnswer({'message': 'Not found'}, 404),
        RevolutAnswer(b'<html>', 404),
        RevolutAnswer({}, 401),
        RevolutAnswer(b'', 302),
    ]

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return answers.pop(0)

    monkeypatch.setattr(sync_connectors.requests, 'get', fake_get)
    assert sync_connectors.fetch_revolut_wallet(REVOLUT_SESSION) == {
        'wallet_id': 'w-9', 'pockets': [{'id': 'p1', 'type': 'SAVINGS_EXTERNAL', 'currency': 'USD', 'balance': 12345}]}
    assert [sync_connectors.fetch_revolut_wallet(REVOLUT_SESSION) for _ in range(5)] == [None] * 5
    url, kwargs = calls[0]
    assert url == 'https://app.revolut.com/api/retail/user/current/wallet'
    assert kwargs['allow_redirects'] is False
    assert (kwargs['headers']['cookie'], kwargs['headers']['x-device-id']) == ('token=secret', 'device-1')


@pytest.mark.parametrize('payload, named', [
    ([{'id': CUSTOM_CATEGORY.upper(), 'name': ' Coffee '}, {'id': 'groceries', 'name': 'Built in'},
      {'id': UNNAMED_CATEGORY, 'name': ''}, 'junk'], {CUSTOM_CATEGORY: 'Coffee'}),
    ({'total': 1, 'categories': [{'id': CUSTOM_CATEGORY, 'name': 'Coffee'}]}, {CUSTOM_CATEGORY: 'Coffee'}),
    ({'message': 'Not found'}, {}),
    ('nothing', {}),
])
def test_fetch_revolut_custom_categories_reads_names_or_nothing(monkeypatch, payload, named):
    monkeypatch.setattr(sync_connectors.requests, 'get', lambda *a, **k: RevolutAnswer(payload))
    assert sync_connectors.fetch_revolut_custom_categories(REVOLUT_SESSION) == named


def test_fetch_revolut_custom_categories_never_fails(monkeypatch):
    monkeypatch.setattr(sync_connectors.requests, 'get', lambda *a, **k: RevolutAnswer({}, 401))
    assert sync_connectors.fetch_revolut_custom_categories(REVOLUT_SESSION) == {}


def test_an_expired_revolut_session_says_to_log_in_again(monkeypatch):
    monkeypatch.setattr(sync_connectors.requests, 'get', lambda *a, **k: RevolutAnswer({'code': 9039}))
    with pytest.raises(SyncError, match='session expired') as excinfo:
        sync_connectors.fetch_revolut_transactions(REVOLUT_SESSION, date.today())
    assert excinfo.value.action == 'login'


def test_revolut_window_only_reads_requests_to_revolut_itself():
    api = 'https://app.revolut.com/api/retail/user/current/transactions/last'
    assert sync_connectors.revolut_url_ids(f'{api}?count=50&walletId=w-1') == ('w-1', '')
    assert sync_connectors.revolut_url_ids(f'{api}?internalPocketId=p-1') == ('', 'p-1')
    for url in (
        'https://evil.example/api/retail/user/current/wallet?walletId=w-1',
        'https://app.revolut.com.evil.example/api/retail/user/current/wallet?walletId=w-1',
        'https://evil.example/?next=app.revolut.com/api/&walletId=w-1',
        'http://app.revolut.com/api/retail/user/current/wallet?walletId=w-1',
        'https://app.revolut.com/start?walletId=w-1',
    ):
        assert sync_connectors.revolut_url_ids(url) == ('', '')
        assert sync_connectors.revolut_api_path(url) is None
        assert not sync_connectors.is_revolut_session_response(url, 200, {'x-device-id': 'd'})

    logged_in = 'https://app.revolut.com/api/retail/user/current/wallet'
    assert sync_connectors.is_revolut_session_response(logged_in, 200, {'x-device-id': 'd'})
    assert not sync_connectors.is_revolut_session_response(logged_in, 401, {'x-device-id': 'd'})
    assert not sync_connectors.is_revolut_session_response(logged_in, 200, {})
    assert not sync_connectors.is_revolut_session_response('https://app.revolut.com/api/retail/signin', 200,
                                                           {'x-device-id': 'd'})


def test_revolut_paths_are_listed_without_ids_or_queries():
    path = sync_connectors.revolut_api_path(
        f'https://app.revolut.com/api/retail/pockets/{CUSTOM_CATEGORY}/statement/20260301?walletId=w-1')
    assert path == '/api/retail/pockets/{id}/statement/{id}'


def test_revolut_session_from_a_browser_request():
    session = sync_connectors.revolut_session_from_headers({
        ':authority': 'app.revolut.com', ':path': '/api/retail/user/current/wallet', 'Cookie': 'token=secret',
        'X-Device-Id': 'device-1', 'accept-encoding': 'br, zstd', 'x-client-version': '100.0',
    })
    assert (session['cookie'], session['device_id']) == ('token=secret', 'device-1')
    assert session['headers'] == {'x-device-id': 'device-1', 'x-client-version': '100.0'}
    # Without a cookie header, the browser's cookie jar is used.
    assert sync_connectors.revolut_session_from_headers({'x-device-id': 'd'}, 'a=1; b=2')['cookie'] == 'a=1; b=2'


def test_the_revolut_window_needs_playwright_and_only_opens_once(monkeypatch, tmp_path):
    assert sync_connectors._revolut_window_lock.acquire(blocking=False)
    try:
        with pytest.raises(SyncError, match='already open'):
            sync_connectors.capture_revolut_session(str(tmp_path / 'profile'))
    finally:
        sync_connectors._revolut_window_lock.release()
    assert not (tmp_path / 'profile').exists()

    monkeypatch.setitem(__import__('sys').modules, 'playwright.sync_api', None)
    with pytest.raises(SyncError, match='needs Playwright'):
        sync_connectors.capture_revolut_session(str(tmp_path / 'profile'))


# --- Revolut credit card in an account of its own ---------------------------------

CARD = {'id': 'cred', 'type': 'CREDIT'}


def revolut_card_csv():
    """A card that bought 20.00 and 3.31, was repaid in full on the 27th from the
    current account, then bought 9.99; a reverted purchase never counts."""
    text, _ = sync_connectors.revolut_transactions_to_csv([
        revolut_tx('p1', -2000, 3, account=CARD, balance=-2000, merchant={'name': 'Cafe'}, category='restaurants'),
        revolut_tx('p2', -331, 5, account=CARD, balance=-2331, type='ATM', description='Cash withdrawal'),
        revolut_tx('gone', -5000, 6, account=CARD, balance=-2331, state='REVERTED'),
        revolut_tx('pay', -2331, 27, id='rep-1', type='TRANSFER', description='To EUR', category='transfers',
                   account={'id': 'cur', 'type': 'CURRENT'}),
        revolut_tx('card', 2331, 27, id='rep-1', type='TRANSFER', description='From EUR', category='transfers',
                   account=CARD, balance=0),
        revolut_tx('p3', -999, 28, account=CARD, balance=-999, merchant={'name': 'Shop'}),
    ], {})
    return text


def card_settings(db, user_id, **extra):
    cash_id = make_account(db, user_id, 'Revolut EUR')
    card_id = make_account(db, user_id, 'Revolut card', account_type='credit')
    return cash_id, card_id, {'currency_accounts': {'EUR': cash_id}, 'enabled_currencies': ['EUR'],
                              'credit_account_id': card_id, **extra}


def peers(db):
    return {row['id_transaction']: row['peer'] for row in db.execute(
        """SELECT t.id_transaction, p.id_transaction AS peer FROM transactions t
           LEFT JOIN transactions p ON p.id = t.transfer_peer_id""")}


def test_revolut_card_purchases_are_booked_in_its_own_account(db, user_id):
    write_source_file('revolut', '2026_03_29_sync.csv', revolut_card_csv())
    cash_id, card_id, settings = card_settings(db, user_id)
    # Until now, without a card account: the repayment was the card's spending.
    import_with_settings(db, user_id, 'revolut', {**settings, 'credit_account_id': None})
    assert transaction_rows(db) == [('rev_pay', cash_id, 'expense', 23.31)]

    plan = ft.build_bank_import_plan(db, user_id, 'revolut', dict(settings))
    assert {key: plan['card_plan'][key] for key in ('count', 'repayments', 'opening', 'balance')} == {
        'count': 4, 'repayments': 1, 'opening': Decimal('0.00'), 'balance': Decimal('-9.99')}
    result = import_with_settings(db, user_id, 'revolut', dict(settings))

    assert result['imported'] == 4
    assert transaction_rows(db) == [
        ('rev_card', card_id, 'transfer', 23.31),
        ('rev_p1', card_id, 'expense', 20.0),
        ('rev_p2', card_id, 'expense', 3.31),
        ('rev_p3', card_id, 'expense', 9.99),
        # The repayment already booked as spending is now the transfer that paid the card.
        ('rev_pay', cash_id, 'transfer', -23.31),
    ]
    assert (peers(db)['rev_pay'], peers(db)['rev_card']) == ('rev_card', 'rev_pay')
    assert db.execute("SELECT payee FROM transactions WHERE id_transaction = 'rev_p1'").fetchone()[0] == 'Cafe'
    # The card owes what Revolut says, and the cash account paid 23.31 either way.
    assert ft.get_account_current_balance(db, user_id, card_id) == pytest.approx(-9.99)
    assert ft.get_account_current_balance(db, user_id, cash_id) == pytest.approx(-23.31)
    assert any('the account stands at' in message and 'as Revolut says' in message
               for message, _ in ft.bank_import_result_messages('revolut', result))

    again = import_with_settings(db, user_id, 'revolut', dict(settings))
    assert (again['imported'], again['updated'], again['card_repayments_linked']) == (0, 5, 0)


def test_revolut_card_repayment_booked_by_the_bank_feed_becomes_the_transfer(db, user_id):
    write_source_file('revolut', '2026_03_29_sync.csv', revolut_card_csv())
    cash_id, card_id, settings = card_settings(db, user_id)
    # The bank feed books Revolut's cash: the wallet's own repayment leg is skipped,
    # and the feed's row (a day later, as spending) is the one that paid the card.
    save_setting(db, user_id, 'enable_banking.revolut_bank', CONSENT)
    save_setting(db, user_id, 'bank_import.revolut_bank',
                 {'currency_accounts': {f'{IBAN_A} EUR': cash_id}, 'from_date': '2026-03-01'})
    db.execute(
        """INSERT INTO transactions (user_id, account_id, transaction_type, amount, description, payee, date, id_transaction)
           VALUES (?, ?, 'expense', 23.31, 'Pago tarjeta', '', '2026-03-28', 'rvb_x1'),
                  (?, ?, 'expense', 23.31, 'Something else', '', '2026-03-10', 'rvb_x2')""",
        (user_id, cash_id, user_id, cash_id))
    db.commit()

    result = import_with_settings(db, user_id, 'revolut', dict(settings))

    assert result['card_repayments_linked'] == 1
    rows = {row[0]: row[1:] for row in transaction_rows(db)}
    assert 'rev_pay' not in rows
    assert rows['rvb_x1'] == (cash_id, 'transfer', -23.31)
    assert rows['rvb_x2'] == (cash_id, 'expense', 23.31)  # same amount, too far from the repayment
    assert peers(db)['rev_card'] == 'rvb_x1'


def test_a_revolut_card_repayment_arriving_later_in_the_bank_feed_is_linked_then(db, user_id):
    write_source_file('revolut', '2026_03_29_sync.csv', revolut_card_csv())
    cash_id, card_id, settings = card_settings(db, user_id)
    save_setting(db, user_id, 'enable_banking.revolut_bank', CONSENT)
    bank_settings = {'currency_accounts': {f'{IBAN_A} EUR': cash_id}, 'enabled_currencies': [f'{IBAN_A} EUR'],
                     'from_date': '2026-03-01'}
    save_setting(db, user_id, 'bank_import.revolut_bank', bank_settings)
    import_with_settings(db, user_id, 'revolut', dict(settings))
    assert peers(db)['rev_card'] is None

    write_source_file('revolut_bank', '2026_03_30_api.csv', open_banking_csv(
        (eb_account('uid-a', IBAN_A), [eb_transaction('r1', '23.31', 'DBIT', booking_date='2026-03-28')])))
    result = import_with_settings(db, user_id, 'revolut_bank', dict(bank_settings))

    assert result['card_repayments_linked'] == 1
    paid = peers(db)['rev_card']
    assert paid.startswith('rvb_')
    assert dict((row[0], row[2:]) for row in transaction_rows(db))[paid] == ('transfer', -23.31)


def test_revolut_card_from_a_date_opens_with_what_it_owed(db, user_id):
    write_source_file('revolut', '2026_03_29_sync.csv', revolut_card_csv())
    cash_id, card_id, settings = card_settings(db, user_id, credit_from_date='2026-03-28')
    import_with_settings(db, user_id, 'revolut', {**settings, 'credit_account_id': None})

    result = import_with_settings(db, user_id, 'revolut', dict(settings))

    # Earlier purchases were spending through their repayment, which stays an expense.
    assert transaction_rows(db) == [('rev_p3', card_id, 'expense', 9.99), ('rev_pay', cash_id, 'expense', 23.31)]
    assert result['card_repayments_linked'] == 0
    assert ft.get_account_current_balance(db, user_id, card_id) == pytest.approx(-9.99)

    # Starting between a purchase and its repayment: the card account opens owing it.
    other_cash, other_card, _ = None, make_account(db, user_id, 'Card from the 10th', account_type='credit'), None
    import_with_settings(db, user_id, 'revolut', {**settings, 'credit_account_id': other_card,
                                                  'credit_from_date': '2026-03-10'})
    assert db.execute('SELECT opening_balance FROM accounts WHERE id = ?', (other_card,)).fetchone()[0] == -23.31
    assert ft.get_account_current_balance(db, user_id, other_card) == pytest.approx(-9.99)


def test_a_revolut_card_repayment_split_by_hand_stays_split(db, user_id):
    write_source_file('revolut', '2026_03_29_sync.csv', revolut_card_csv())
    cash_id, card_id, settings = card_settings(db, user_id)
    import_with_settings(db, user_id, 'revolut', dict(settings))
    db.execute("UPDATE transactions SET transfer_peer_id = NULL WHERE id_transaction IN ('rev_pay', 'rev_card')")
    db.commit()
    assert import_with_settings(db, user_id, 'revolut', dict(settings))['card_repayments_linked'] == 0
    assert peers(db)['rev_card'] is None


def test_revolut_card_account_must_be_its_own_and_shows_on_the_import_page(client, db, user_id):
    write_source_file('revolut', '2026_03_29_sync.csv', revolut_card_csv())
    cash_id, card_id, settings = card_settings(db, user_id)
    assert ft.validate_bank_import_settings(db, user_id, 'revolut', {**settings, 'credit_account_id': cash_id}) \
        == 'Pick an account of its own for the credit card.'
    assert ft.validate_bank_import_settings(db, user_id, 'revolut', {**settings, 'credit_account_id': 999999}) \
        == 'Invalid account selected.'

    page = page_text(client.post('/import/bank/preview', data={
        'source': 'revolut', 'currencies': ['EUR'], 'enabled_EUR': 'on', 'account_EUR': cash_id,
        'credit_account_id': card_id}))
    assert 'Credit card account (optional)' in page
    assert 'Credit card → Revolut card:' in page and '4 rows, 1 of them repayments' in page
    assert 'Revolut says the card stands at' in page
    # Other sources have no card to map.
    assert page.count('name="credit_account_id"') == 1


def add_category(db, user_id, name, category_type='expense'):
    category_id = db.execute('INSERT INTO categories (user_id, name, category_type) VALUES (?, ?, ?)',
                             (user_id, name, category_type)).lastrowid
    db.commit()
    return category_id


def categories_of(db):
    return {row['id_transaction']: (row['transaction_type'], row['name']) for row in db.execute(
        """SELECT t.id_transaction, t.transaction_type, c.name FROM transactions t
           LEFT JOIN categories c ON c.id = t.category_id""")}


def test_a_revolut_card_refund_counts_against_the_purchase_it_reverses(db, user_id):
    # A refund is income in its purchase's category, so the two cancel there: the
    # purchase it names first, else one of the same merchant; never a repayment.
    home = add_category(db, user_id, 'Home')
    add_category(db, user_id, 'Shopping')
    text, _ = sync_connectors.revolut_transactions_to_csv([
        revolut_tx('cash', -15600, 3, account=CARD, balance=-15600, type='ATM', description='Cash at 9000'),
        revolut_tx('cash-back', 15600, 3, account=CARD, balance=0, type='CARD_REFUND',
                   description='Refund from Cash at 9000', merchant={'name': 'ATM Bank'}),
        revolut_tx('p1', -2000, 4, account=CARD, balance=-2000, description='Shop* 111', merchant={'name': 'Shop'},
                   category='shopping'),
        revolut_tx('part', 500, 9, account=CARD, balance=-1500, type='CARD_REFUND', description='Refund from Shop* 999',
                   merchant={'name': 'Shop'}, category='shopping'),
        revolut_tx('fee', -80, 10, account=CARD, balance=-1580, type='ATM', description='Cash at 7000'),
        revolut_tx('fee-back', 80, 9, account=CARD, balance=-1500, type='REFUND', description='Cash at 7000'),
        revolut_tx('lone', 300, 12, account=CARD, balance=-1200, type='CARD_REFUND', description='Refund from Nowhere'),
    ], {})
    write_source_file('revolut', '2026_03_29_sync.csv', text)
    cash_id, card_id, settings = card_settings(db, user_id)
    # The purchases were put in categories by hand before their refunds came in.
    import_with_settings(db, user_id, 'revolut', {**settings, 'credit_from_date': '2026-03-20'})
    card_only = {**settings, 'credit_from_date': None}
    text_purchases, _ = sync_connectors.revolut_transactions_to_csv([
        revolut_tx('cash', -15600, 3, account=CARD, balance=-15600, type='ATM', description='Cash at 9000'),
        revolut_tx('p1', -2000, 4, account=CARD, balance=-2000, description='Shop* 111', merchant={'name': 'Shop'},
                   category='shopping'),
        revolut_tx('fee', -80, 10, account=CARD, balance=-1580, type='ATM', description='Cash at 7000'),
    ], {})
    write_source_file('revolut', '2026_03_29_sync.csv', text_purchases)
    import_with_settings(db, user_id, 'revolut', dict(card_only))
    db.execute("UPDATE transactions SET category_id = ? WHERE id_transaction IN ('rev_cash', 'rev_p1', 'rev_fee')", (home,))
    db.commit()

    write_source_file('revolut', '2026_03_29_sync.csv', text)
    result = import_with_settings(db, user_id, 'revolut', dict(card_only))

    assert (result['imported'], result['card_repayments_linked']) == (4, 0)
    booked = categories_of(db)
    assert booked['rev_cash-back'] == ('income', 'Home')   # the purchase it names
    assert booked['rev_part'] == ('income', 'Home')        # none named like it: the same merchant's
    assert booked['rev_fee-back'] == ('income', 'Home')    # a fee back a day early, under the purchase's description
    assert booked['rev_lone'] == ('income', None)          # no purchase to count against
    assert peers(db)['rev_cash-back'] is None
    assert ft.get_account_current_balance(db, user_id, card_id) == pytest.approx(-12.0)

    # A category changed by hand afterwards survives the next import.
    db.execute("""UPDATE transactions SET category_id = (SELECT id FROM categories WHERE name = 'Shopping')
                  WHERE id_transaction = 'rev_part'""")
    db.commit()
    import_with_settings(db, user_id, 'revolut', dict(card_only))
    assert categories_of(db)['rev_part'] == ('income', 'Shopping')


def test_a_revolut_refund_between_purchases_of_several_categories_keeps_revolut_s_label(db, user_id):
    home = add_category(db, user_id, 'Home')
    add_category(db, user_id, 'Shopping')
    current = {'id': 'cur', 'type': 'CURRENT'}
    purchases = [
        revolut_tx('a1', -4000, 2, account=current, description='Store* AAA', merchant={'name': 'Store'}, category='shopping'),
        revolut_tx('a2', -6000, 3, account=current, description='Store* BBB', merchant={'name': 'Store'}, category='shopping'),
    ]
    refund = revolut_tx('back', 1000, 8, account=current, type='CARD_REFUND', description='Refund from Store* ZZZ',
                        merchant={'name': 'Store'}, category='shopping')
    cash_id = make_account(db, user_id, 'Revolut EUR')
    settings = {'currency_accounts': {'EUR': cash_id}, 'enabled_currencies': ['EUR']}
    write_source_file('revolut', '2026_03_05_sync.csv', sync_connectors.revolut_transactions_to_csv(purchases, {})[0])
    import_with_settings(db, user_id, 'revolut', dict(settings))
    db.execute("UPDATE transactions SET category_id = ? WHERE id_transaction = 'rev_a2'", (home,))
    db.commit()

    write_source_file('revolut', '2026_03_09_sync.csv',
                      sync_connectors.revolut_transactions_to_csv(purchases + [refund], {})[0])
    import_with_settings(db, user_id, 'revolut', dict(settings))

    # Shopping and Home are both possible: the refund stays where Revolut's label puts it.
    assert categories_of(db)['rev_back'] == ('income', 'Shopping')


def test_a_revolut_refund_in_the_bank_feed_takes_its_purchase_s_category(db, user_id):
    home = add_category(db, user_id, 'Home')
    add_category(db, user_id, 'Shopping')
    cash_id = make_account(db, user_id, 'Revolut EUR')
    save_setting(db, user_id, 'enable_banking.revolut_bank', CONSENT)
    save_setting(db, user_id, 'bank_import.revolut_bank',
                 {'currency_accounts': {f'{IBAN_A} EUR': cash_id}, 'from_date': '2026-03-01'})
    # The bank feed booked the purchase (since put in Home by hand) and its refund, uncategorised.
    db.execute(
        """INSERT INTO transactions (user_id, account_id, category_id, transaction_type, amount, description, payee, date, id_transaction)
           VALUES (?, ?, ?, 'expense', 79.99, 'Store* AAA', 'Store', '2026-03-05', 'rvb_buy'),
                  (?, ?, NULL, 'income', 79.99, 'Store', '', '2026-03-12', 'rvb_back')""",
        (user_id, cash_id, home, user_id, cash_id))
    db.commit()
    current = {'id': 'cur', 'type': 'CURRENT'}
    write_source_file('revolut', '2026_03_13_sync.csv', sync_connectors.revolut_transactions_to_csv([
        revolut_tx('w-back', 7999, 12, account=current, type='CARD_REFUND', description='Refund from Store* AAA',
                   merchant={'name': 'Store'}, category='shopping'),
    ], {})[0])

    result = import_with_settings(db, user_id, 'revolut', {'currency_accounts': {'EUR': cash_id}, 'enabled_currencies': ['EUR']})

    assert result['bank_feed_categorized'] == 1
    assert categories_of(db)['rvb_back'] == ('income', 'Home')
    assert 'rev_w-back' not in categories_of(db)  # the wallet's own row is the bank feed's


def test_only_revolut_s_device_cookies_stay_in_the_login_window_s_profile():
    cookies = [
        {'name': 'revo_device_id', 'value': 'dev-1', 'domain': '.revolut.com', 'path': '/', 'expires': 1999999999.5,
         'httpOnly': False, 'secure': True, 'sameSite': 'Lax'},
        {'name': 'revo_hardware_id', 'value': 'hw-1', 'domain': 'app.revolut.com', 'path': '/', 'expires': -1,
         'httpOnly': False, 'secure': True, 'sameSite': 'None'},
        {'name': 'token', 'value': 'the session', 'domain': '.revolut.com', 'path': '/', 'expires': -1,
         'httpOnly': True, 'secure': True, 'sameSite': 'Lax'},
        {'name': 'revo_device_id', 'value': 'elsewhere', 'domain': 'notrevolut.com', 'path': '/'},
        {'name': 'revo_device_id', 'value': 'elsewhere', 'domain': 'revolut.com.evil.example', 'path': '/'},
    ]
    kept = sync_connectors.revolut_device_cookies(cookies)
    assert [(cookie['name'], cookie['value'], cookie['domain']) for cookie in kept] == [
        ('revo_device_id', 'dev-1', '.revolut.com'), ('revo_hardware_id', 'hw-1', 'app.revolut.com')]
    assert kept[0] == cookies[0]
    assert 'the session' not in str(kept)
