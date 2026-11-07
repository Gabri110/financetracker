"""Re-imports, the generic CSV import, backups, rules and deletes."""
import csv
import io
import os
import zipfile
from datetime import datetime
from decimal import Decimal

import openpyxl
import pytest

import app as ft
import sync_connectors
from tests.helpers import add_operation, make_account, make_holding, make_investment_account, write_xlsx


def category_id(db, user_id, name):
    return db.execute('SELECT id FROM categories WHERE user_id = ? AND name = ?', (user_id, name)).fetchone()['id']


def bank_row(account_id, amount, **overrides):
    row = {
        'account_id': account_id, 'category_text': '', 'description': 'Coffee', 'payee': 'Cafe',
        'transaction_type': 'expense' if Decimal(amount) < 0 else 'income', 'amount': Decimal(amount),
        'date': '2026-03-02', 'id_transaction': 'rev_1', 'legacy_id': None,
    }
    row.update(overrides)
    return row


def test_bank_reimport_keeps_manual_category_and_type(app, db, user_id):
    account_id = make_account(db, user_id)
    ft.upsert_bank_transactions(db, user_id, [bank_row(account_id, '-3.50')])
    groceries = category_id(db, user_id, 'Groceries')
    db.execute("UPDATE transactions SET category_id = ?, transaction_type = 'transfer'", (groceries,))
    db.commit()

    imported, updated, migrated, errors = ft.upsert_bank_transactions(db, user_id, [bank_row(account_id, '-4.00')])

    assert (imported, updated, migrated, errors) == (0, 1, 0, [])
    row = db.execute('SELECT category_id, transaction_type, amount FROM transactions').fetchone()
    # A transfer keeps the bank's sign: money out of the account.
    assert (row['category_id'], row['transaction_type'], row['amount']) == (groceries, 'transfer', -4.0)


def test_bank_import_migrates_legacy_id(app, db, user_id):
    account_id = make_account(db, user_id)
    ft.upsert_bank_transactions(db, user_id, [bank_row(account_id, '-1', id_transaction='old-raw-id')])
    result = ft.upsert_bank_transactions(
        db, user_id, [bank_row(account_id, '-1', id_transaction='rev_new', legacy_id='old-raw-id')]
    )
    assert result[:3] == (0, 0, 1)
    assert [r[0] for r in db.execute('SELECT id_transaction FROM transactions')] == ['rev_new']


def test_an_expense_rule_beats_the_banks_transfers_label(app, db, user_id):
    account_id = make_account(db, user_id)
    add_rule(db, user_id, 'landlord', 'Housing', match_field='payee')
    ft.upsert_bank_transactions(db, user_id, [
        bank_row(account_id, '-800', category_text='transfers', payee='Landlord SL', description='Rent'),
    ])
    row = db.execute('SELECT category_id, transaction_type FROM transactions').fetchone()
    assert (row['category_id'], row['transaction_type']) == (category_id(db, user_id, 'Housing'), 'expense')


def test_the_banks_transfers_label_without_a_rule_is_still_a_transfer(app, db, user_id):
    account_id = make_account(db, user_id)
    db.execute("DELETE FROM categories WHERE user_id = ? AND category_type = 'transfer'", (user_id,))
    db.commit()
    ft.upsert_bank_transactions(db, user_id, [
        bank_row(account_id, '-50', category_text='transfers', payee='Me', description='To savings'),
    ])
    assert db.execute('SELECT transaction_type FROM transactions').fetchone()[0] == 'transfer'


def test_a_category_name_like_the_label_does_not_override_it(app, db, user_id):
    account_id = make_account(db, user_id)
    db.execute("INSERT INTO categories (user_id, name, category_type) VALUES (?, 'Transfers to family', 'expense')",
               (user_id,))
    db.commit()
    ft.upsert_bank_transactions(db, user_id, [
        bank_row(account_id, '-200', category_text='transfers', payee='Me', description='To savings'),
    ])
    assert db.execute('SELECT transaction_type FROM transactions').fetchone()[0] == 'transfer'


def test_csv_import_keeps_an_explicit_type_and_your_own_category(client, db, user_id):
    account_id = make_account(db, user_id)
    db.execute("INSERT INTO categories (user_id, name, category_type) VALUES (?, 'Ahorros', 'expense')", (user_id,))
    db.commit()
    upload_csv(client, account_id,
               'DATE;AMOUNT;CATEGORY;DESCRIPTION;PAYEE;TRANSACTION_TYPE\n'
               '01/02/2026;-50;Ahorros;Piggy bank;;expense\n'
               '02/02/2026;-60;Ahorros;Piggy bank;;\n'
               '03/02/2026;-70;transferencia;Move;;\n')
    rows = [tuple(r) for r in db.execute('SELECT amount, transaction_type FROM transactions ORDER BY date')]
    assert rows == [(50.0, 'expense'), (60.0, 'expense'), (-70.0, 'transfer')]


def test_csv_import_explicit_type_beats_a_transfer_category(client, db, user_id):
    account_id = make_account(db, user_id)
    upload_csv(client, account_id,
               'DATE;AMOUNT;CATEGORY;DESCRIPTION;PAYEE;TRANSACTION_TYPE\n01/02/2026;-40;Transfer;dinner share;Ana;expense\n')
    assert tuple(db.execute('SELECT amount, transaction_type FROM transactions').fetchone()) == (40.0, 'expense')


def test_csv_import_skips_a_shifted_row(client, db, user_id):
    account_id = make_account(db, user_id)
    upload_csv(client, account_id,
               'DATE,AMOUNT,CATEGORY,DESCRIPTION,PAYEE\n'
               '01/02/2026,-5,,Coffee,Bar\n'
               '02/02/2026,-1,50,Groceries,Coffee,Bar\n')
    with client.session_transaction() as sess:
        messages = [message for _, message in sess['_flashes']]
    assert any(message.startswith('Row 3: more fields than the header') for message in messages)
    assert [tuple(r) for r in db.execute('SELECT amount, description FROM transactions')] == [(5.0, 'Coffee')]


def test_csv_import_accepts_a_trailing_separator_on_every_row(client, db, user_id):
    account_id = make_account(db, user_id)
    upload_csv(client, account_id, 'DATE;AMOUNT;DESCRIPTION\n01/02/2026;-5;Coffee;\n02/02/2026;-6;Tea;\n')
    assert db.execute('SELECT COUNT(*) FROM transactions').fetchone()[0] == 2


def test_csv_import_expense_rule_beats_a_transfer_like_category(client, db, user_id):
    account_id = make_account(db, user_id)
    add_rule(db, user_id, 'landlord', 'Housing', match_field='payee')
    upload_csv(client, account_id, 'DATE;AMOUNT;CATEGORY;DESCRIPTION;PAYEE\n01/02/2026;-800;transfers;Rent;Landlord SL\n')
    assert db.execute('SELECT transaction_type FROM transactions').fetchone()[0] == 'expense'


OPEN_BANKING_IBAN_A = 'ES1100000000000000000001'
OPEN_BANKING_IBAN_B = 'ES2200000000000000000002'


def open_banking_rows(entries, accounts):
    """Parsed Enable Banking rows for (iban, ref, amount) entries, mapped to app accounts by IBAN."""
    text = sync_connectors.rows_to_csv_text(sync_connectors.OPEN_BANKING_CSV_FIELDS, [
        {'account_key': iban, 'account_iban': iban, 'id': ref, 'booking_date': '2026-03-02', 'amount': amount,
         'currency': 'EUR', 'description': f'Entry {ref}', 'payee': '', 'status': 'BOOK'}
        for iban, ref, amount in entries
    ])
    return [{**row, 'account_id': accounts[row['mapping_key']]}
            for row in ft.parse_open_banking_csv(text, 'bki')['rows']]


def test_open_banking_entries_with_the_same_reference_in_two_accounts_are_both_kept(app, db, user_id):
    main = make_account(db, user_id, 'Main')
    savings = make_account(db, user_id, 'Savings', account_type='savings')
    accounts = {OPEN_BANKING_IBAN_A: main, OPEN_BANKING_IBAN_B: savings}
    rows = open_banking_rows([(OPEN_BANKING_IBAN_A, '123', '-10.00'), (OPEN_BANKING_IBAN_B, '123', '99.00')], accounts)
    ft.upsert_bank_transactions(db, user_id, rows)
    ft.upsert_bank_transactions(db, user_id, rows)  # a later sync moves nothing
    assert sorted(tuple(r) for r in db.execute('SELECT account_id, amount FROM transactions')) == [
        (main, 10.0), (savings, 99.0),
    ]
    assert not any(OPEN_BANKING_IBAN_A in r[0] for r in db.execute('SELECT id_transaction FROM transactions'))


def test_a_renewed_consent_does_not_duplicate_an_account_without_iban(app, db, user_id, monkeypatch):
    card = make_account(db, user_id, 'Card', account_type='credit')
    entry = {'entry_reference': 'c1', 'transaction_amount': {'amount': '9.99', 'currency': 'EUR'},
             'credit_debit_indicator': 'DBIT', 'booking_date': '2026-03-02', 'status': 'BOOK'}

    def sync_once(session_uid, identification_hash):
        client = object.__new__(sync_connectors.EnableBankingClient)
        monkeypatch.setattr(client, '_request', lambda *a, **k: {'session_id': 's', 'accounts': [
            {'uid': session_uid, 'identification_hash': identification_hash, 'currency': 'EUR'}]}, raising=False)
        [account] = client.create_session('code')['accounts']  # a card: no IBAN
        text = sync_connectors.rows_to_csv_text(
            sync_connectors.OPEN_BANKING_CSV_FIELDS,
            sync_connectors.open_banking_transactions_to_rows(account, [entry]),
        )
        rows = [{**row, 'account_id': card} for row in ft.parse_open_banking_csv(text, 'bki')['rows']]
        return ft.upsert_bank_transactions(db, user_id, rows)

    assert sync_once('uid-first-consent', None)[:2] == (1, 0)  # a consent saved before identification_hash
    assert sync_once('uid-after-renewal', 'stable-hash')[:2] == (0, 1)
    assert sync_once('uid-next-renewal', 'stable-hash')[:2] == (0, 1)
    assert db.execute('SELECT COUNT(*) FROM transactions').fetchone()[0] == 1


@pytest.mark.parametrize('account_key, hashed', [(OPEN_BANKING_IBAN_A, True), ('uid-a', False)])
def test_open_banking_files_from_before_the_iban_column(account_key, hashed):
    text = 'account_key,account_uid,id,booking_date,value_date,amount,currency,description,payee,status\n' \
           f'{account_key},uid-a,r1,2026-03-02,,-5.00,EUR,Coffee,,BOOK\n'
    [row] = ft.parse_open_banking_csv(text, 'bki')['rows']
    assert row['id_transaction'] == (ft.open_banking_id('bki', account_key, 'r1') if hashed else 'bki_r1')


def test_open_banking_legacy_ids_migrate_only_within_their_account(app, db, user_id):
    main = make_account(db, user_id, 'Main')
    savings = make_account(db, user_id, 'Savings', account_type='savings')
    db.execute(
        '''INSERT INTO transactions (user_id, account_id, transaction_type, amount, description, date, id_transaction)
           VALUES (?, ?, 'expense', 10, 'Entry 123', '2026-03-02', 'bki_123')''',
        (user_id, main),
    )
    db.commit()
    accounts = {OPEN_BANKING_IBAN_A: main, OPEN_BANKING_IBAN_B: savings}

    # The other account's entry with the same reference is a new row, not a move.
    ft.upsert_bank_transactions(db, user_id, open_banking_rows([(OPEN_BANKING_IBAN_B, '123', '99.00')], accounts))
    # The same account's entry renames the old row in place.
    result = ft.upsert_bank_transactions(db, user_id, open_banking_rows([(OPEN_BANKING_IBAN_A, '123', '-10.00')], accounts))
    assert result[:3] == (0, 0, 1)
    assert sorted(tuple(r) for r in db.execute('SELECT account_id, id_transaction FROM transactions')) == [
        (main, ft.open_banking_id('bki', OPEN_BANKING_IBAN_A, '123')),
        (savings, ft.open_banking_id('bki', OPEN_BANKING_IBAN_B, '123')),
    ]


def upload_csv(client, account_id, text, encoding='utf-8', **form):
    data = {'file': (io.BytesIO(text.encode(encoding)), 'bank.CSV'), 'account_id': str(account_id),
            'skip_header': 'on', **form}
    return client.post('/import', data=data, content_type='multipart/form-data')


def test_csv_import_columns_by_name_and_idempotent(client, db, user_id):
    account_id = make_account(db, user_id)
    text = (
        'DATE;AMOUNT;DESCRIPTION;PAYEE;TRANSACTION_TYPE\n'
        '31/01/2026;-12,5;Café con leche;Bar Pepe;\n'
        '01/02/2026;100;Move to savings;;transfer\n'
    )
    upload_csv(client, account_id, text, encoding='cp1252')
    upload_csv(client, account_id, text, encoding='cp1252')  # re-import: no duplicates

    rows = db.execute(
        'SELECT date, amount, description, payee, transaction_type FROM transactions ORDER BY date'
    ).fetchall()
    assert [tuple(r) for r in rows] == [
        ('2026-01-31', 12.5, 'Café con leche', 'Bar Pepe', 'expense'),
        ('2026-02-01', 100.0, 'Move to savings', '', 'transfer'),
    ]
    # The account is remembered for next time.
    page = client.get('/import').get_data(as_text=True)
    assert f'value="{account_id}" selected' in page


def test_import_page_has_every_importer_in_its_tabs(client, db, user_id):
    make_investment_account(db, user_id)
    page = client.get('/import').get_data(as_text=True)
    # The bank sources and Mintos, a CSV file of one account and backups, on one page.
    for part in ('id="source-revolut"', 'id="source-edenred_restaurant"', 'id="source-mintos"',
                 'action="/import"', 'action="/import/full"', 'href="/export/database"'):
        assert part in page, part
    assert 'fade show active" id="statements-pane"' in page

    assert 'fade show active" id="backup-pane"' in client.get('/import?tab=backup').get_data(as_text=True)
    # A CSV that can't be imported comes back to its own tab.
    response = client.post('/import', data={}, content_type='multipart/form-data')
    assert response.headers['Location'].endswith('/import?tab=csv')


def read_zip_tables(payload):
    archive = zipfile.ZipFile(io.BytesIO(payload))
    return {name: archive.read(name).decode('utf-8') for name in archive.namelist()}


def make_zip(tables):
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w') as archive:
        for name, text in tables.items():
            archive.writestr(name, text)
    return out.getvalue()


def restore(client, payload):
    return client.post('/import/full', data={'package_file': (io.BytesIO(payload), 'backup.zip')},
                       content_type='multipart/form-data')


def seed_backup_data(client, db, user_id):
    savings = make_account(db, user_id, name='Savings', account_type='savings')
    card = make_account(db, user_id, name='Card', account_type='credit')
    for account_id in (savings, savings, card):  # two identical manual entries in Savings
        client.post('/transactions/add', data={
            'account_id': account_id, 'transaction_type': 'expense', 'amount': '5',
            'description': 'Snack', 'payee': '', 'date': '2026-01-10',
        })


def test_backup_restore_into_same_db_is_a_no_op(client, db, user_id):
    seed_backup_data(client, db, user_id)
    payload = client.get('/export/full.zip').data

    restore(client, payload)

    assert db.execute('SELECT COUNT(*) FROM accounts').fetchone()[0] == 2
    assert db.execute('SELECT COUNT(*) FROM transactions').fetchone()[0] == 3


def test_old_backup_without_account_type_reuses_accounts(client, db, user_id):
    seed_backup_data(client, db, user_id)
    tables = read_zip_tables(client.get('/export/full.zip').data)
    for name, text in tables.items():
        if name.startswith('transactions'):
            rows = list(csv.DictReader(io.StringIO(text)))
            out = io.StringIO()
            headers = [h for h in rows[0].keys() if h != 'ACCOUNT_TYPE']
            writer = csv.DictWriter(out, fieldnames=headers, extrasaction='ignore')
            writer.writeheader()
            writer.writerows(rows)
            tables[name] = out.getvalue()

    restore(client, make_zip(tables))

    types = sorted(r[0] for r in db.execute('SELECT account_type FROM accounts'))
    assert types == ['credit', 'savings']


def test_backup_restores_into_fresh_user(client, app, db, user_id, monkeypatch):
    seed_backup_data(client, db, user_id)
    payload = client.get('/export/full.zip').data

    monkeypatch.setitem(app.config, 'REGISTRATION_ENABLED', True)
    other = app.test_client()
    other.post('/register', data={'username': 'b', 'email': 'b@example.com',
                                  'password': 'secret123', 'confirm_password': 'secret123'})
    other.post('/login', data={'username': 'b', 'password': 'secret123'})
    restore(other, payload)

    other_id = db.execute("SELECT id FROM users WHERE username = 'b'").fetchone()['id']
    accounts = db.execute(
        '''SELECT a.name, a.account_type, COUNT(t.id) AS n FROM accounts a
           LEFT JOIN transactions t ON t.account_id = a.id
           WHERE a.user_id = ? GROUP BY a.id ORDER BY a.name''',
        (other_id,),
    ).fetchall()
    assert [tuple(r) for r in accounts] == [('Card', 'credit', 1), ('Savings', 'savings', 2)]


def register_second_user(app, monkeypatch):
    monkeypatch.setitem(app.config, 'REGISTRATION_ENABLED', True)
    other = app.test_client()
    other.post('/register', data={'username': 'b', 'email': 'b@example.com',
                                  'password': 'secret123', 'confirm_password': 'secret123'})
    other.post('/login', data={'username': 'b', 'password': 'secret123'})
    return other


def test_full_backup_with_colliding_account_names_round_trips(client, app, db, user_id, monkeypatch):
    for name, currency in (('Revolut €', 'EUR'), ('Revolut $', 'USD'), ('revolut', 'GBP')):
        account_id = make_account(db, user_id, name=name, currency=currency)
        client.post('/transactions/add', data={
            'account_id': account_id, 'transaction_type': 'expense', 'amount': '5',
            'description': f'Snack {currency}', 'payee': '', 'date': '2026-01-10',
        })
    payload = client.get('/export/full.zip').data
    names = zipfile.ZipFile(io.BytesIO(payload)).namelist()
    assert len(names) == len(set(names))

    other = register_second_user(app, monkeypatch)
    restore(other, payload)
    other_id = db.execute("SELECT id FROM users WHERE username = 'b'").fetchone()['id']
    restored = db.execute(
        '''SELECT a.name, t.description FROM transactions t JOIN accounts a ON a.id = t.account_id
           WHERE t.user_id = ? ORDER BY a.name''',
        (other_id,),
    ).fetchall()
    assert [tuple(r) for r in restored] == [
        ('Revolut $', 'Snack USD'), ('Revolut €', 'Snack EUR'), ('revolut', 'Snack GBP'),
    ]


def test_category_and_rule_csv_saved_by_excel_import(client, db, user_id):
    categories = '﻿NAME,CATEGORY_TYPE,ICON,COLOR,,\nPets,expense,,#123456,,\nGym,expense,,#654321,,\n'
    client.post('/import/categories', data={'categories_file': (io.BytesIO(categories.encode('utf-8')), 'c.csv')},
                content_type='multipart/form-data')
    names = {row['name'] for row in db.execute('SELECT name FROM categories WHERE user_id = ?', (user_id,))}
    assert {'Pets', 'Gym'} <= names

    rules = '﻿PATTERN,CATEGORY_NAME,CATEGORY_TYPE,MATCH_FIELD,IS_REGEX,PRIORITY\nvet,Pets,expense,description,0,1\n'
    client.post('/import/rules', data={'rules_file': (io.BytesIO(rules.encode('utf-8')), 'r.csv')},
                content_type='multipart/form-data')
    assert db.execute("SELECT COUNT(*) FROM category_rules WHERE user_id = ? AND pattern = 'vet'",
                      (user_id,)).fetchone()[0] == 1


def test_backups_keep_spending_groups(client, app, db, user_id, monkeypatch):
    def group(uid, name='Shopping'):
        return db.execute('SELECT expense_group FROM categories WHERE user_id = ? AND name = ?', (uid, name)).fetchone()[0]

    db.execute("UPDATE categories SET expense_group = 'extraordinary' WHERE user_id = ? AND name = 'Shopping'", (user_id,))
    db.commit()
    payload = client.get('/export/full.zip').data
    categories = read_zip_tables(payload)['categories.csv']
    assert categories.startswith('NAME,CATEGORY_TYPE,ICON,COLOR,EXPENSE_GROUP') and ',extraordinary' in categories

    other = register_second_user(app, monkeypatch)
    other_id = db.execute("SELECT id FROM users WHERE username = 'b'").fetchone()['id']
    assert group(other_id) == 'discretionary'  # its default
    restore(other, payload)
    assert group(other_id) == 'extraordinary'

    xlsx = openpyxl.load_workbook(io.BytesIO(client.get('/export/full.xlsx').data))
    assert [cell.value for cell in xlsx['Categories'][1]] == ft.CATEGORY_EXPORT_HEADERS

    # A categories file from before spending groups leaves the ones set here alone.
    old = 'NAME,CATEGORY_TYPE,ICON,COLOR\nShopping,expense,,#20c997\n'
    client.post('/import/categories', data={'categories_file': (io.BytesIO(old.encode('utf-8')), 'c.csv')},
                content_type='multipart/form-data')
    assert group(user_id) == 'extraordinary'


def test_a_restore_with_a_shifted_row_is_refused_and_writes_nothing(client, app, db, user_id, monkeypatch):
    seed_backup_data(client, db, user_id)
    original = zipfile.ZipFile(io.BytesIO(client.get('/export/full.zip').data))
    edited = io.BytesIO()
    with zipfile.ZipFile(edited, 'w') as archive:
        for name in original.namelist():
            data = original.read(name)
            if name.startswith('transactions_'):
                header = data.decode('utf-8').splitlines()[0]
                columns = len(next(csv.reader([header])))
                # An unquoted comma in a hand-edited description: one field too many.
                data += (','.join(['manual_x', '2026-01-11', '-7.00', '', 'Lunch', ' with Ana'] + ['x'] * (columns - 5)) + '\n').encode()
            archive.writestr(name, data)

    other = register_second_user(app, monkeypatch)
    page = restore(other, edited.getvalue())
    assert page.status_code == 302
    with other.session_transaction() as sess:
        [(_, message)] = sess['_flashes']
    assert 'transactions_' in message and 'more fields than the header' in message
    other_id = db.execute("SELECT id FROM users WHERE username = 'b'").fetchone()['id']
    assert db.execute('SELECT COUNT(*) FROM accounts WHERE user_id = ?', (other_id,)).fetchone()[0] == 0
    assert db.execute('SELECT COUNT(*) FROM transactions WHERE user_id = ?', (other_id,)).fetchone()[0] == 0


def test_a_shifted_row_whose_last_field_was_empty_is_refused_too():
    text = 'A,B,C\n1,2,\n3,x,y,\n'  # the second row's comma pushed an empty C out
    with pytest.raises(ValueError, match='line 3'):
        ft.csv_text_to_dict_rows(text)
    assert ft.csv_text_to_dict_rows('A,B,C,,\n1,2,3,,\n4,5,\n') == [  # padded by a spreadsheet
        {'A': '1', 'B': '2', 'C': '3', '': ''}, {'A': '4', 'B': '5', 'C': '', '': ''},
    ]


def test_zip_backup_resaved_with_a_bom_restores(client, app, db, user_id, monkeypatch):
    seed_backup_data(client, db, user_id)
    original = zipfile.ZipFile(io.BytesIO(client.get('/export/full.zip').data))
    resaved = io.BytesIO()
    with zipfile.ZipFile(resaved, 'w') as archive:
        for name in original.namelist():
            data = original.read(name)
            archive.writestr(name, b'\xef\xbb\xbf' + data if name.endswith('.csv') else data)

    other = register_second_user(app, monkeypatch)
    restore(other, resaved.getvalue())
    other_id = db.execute("SELECT id FROM users WHERE username = 'b'").fetchone()['id']
    assert db.execute('SELECT COUNT(*) FROM accounts WHERE user_id = ?', (other_id,)).fetchone()[0] == 2
    assert db.execute('SELECT COUNT(*) FROM transactions WHERE user_id = ?', (other_id,)).fetchone()[0] == 3


EDENRED_UPLOAD_NAME = 'Edenred_Movimientos_Cuenta_Restaurante_20260101.xlsx'


def edenred_xlsx(tmp_path, amount):
    path = write_xlsx(tmp_path / f'edenred_{amount}.xlsx', [
        ['Movimientos'],
        ['Fecha', 'Detalle', 'Importe'],
        [datetime(2026, 1, 3, 13, 0), 'Bar Pepe - Madrid', amount],
    ])
    with open(path, 'rb') as handle:
        return handle.read()


def upload_to_sync(client, payload, name=EDENRED_UPLOAD_NAME):
    return client.post('/sync/upload/edenred_restaurant', data={'file': (io.BytesIO(payload), name)},
                       content_type='multipart/form-data', follow_redirects=True).get_data(as_text=True)


def edenred_folder_entries():
    return sorted(os.listdir(ft.BANK_IMPORT_SOURCES['edenred_restaurant']['folder']))


def test_unreadable_upload_is_not_kept_and_the_source_still_imports(client, db, user_id, tmp_path):
    account_id = make_account(db, user_id, 'Edenred')
    ft.set_user_setting(db, user_id, 'bank_import.edenred_restaurant', {'account_id': account_id})
    db.commit()

    page = upload_to_sync(client, b'not really a spreadsheet')
    assert 'The file was not added.' in page
    assert edenred_folder_entries() == []

    page = upload_to_sync(client, edenred_xlsx(tmp_path, 12.5))
    assert 'Edenred Restaurante: imported 1 new' in page


def test_a_broken_mobility_file_is_refused_from_the_restaurant_card(client, monkeypatch):
    # As in the real config (conftest gives every source its own folder): both cards share one.
    shared = ft.BANK_IMPORT_SOURCES['edenred_restaurant']['folder']
    monkeypatch.setitem(ft.BANK_IMPORT_SOURCES['edenred_mobility'], 'folder', shared)
    page = upload_to_sync(client, b'broken', name='Edenred_Movimientos_Cuenta_Movilidad_20260101.xlsx')
    assert 'The file was not added.' in page
    assert edenred_folder_entries() == []


def test_a_corrected_same_name_upload_replaces_a_broken_file(client, db, user_id, tmp_path):
    account_id = make_account(db, user_id, 'Edenred')
    ft.set_user_setting(db, user_id, 'bank_import.edenred_restaurant', {'account_id': account_id})
    db.commit()
    folder = ft.BANK_IMPORT_SOURCES['edenred_restaurant']['folder']
    with open(os.path.join(folder, EDENRED_UPLOAD_NAME), 'wb') as handle:
        handle.write(b'truncated')  # left by an older version that saved uploads unchecked

    page = upload_to_sync(client, edenred_xlsx(tmp_path, 12.5))
    assert 'Edenred Restaurante: imported 1 new' in page
    assert edenred_folder_entries() == [EDENRED_UPLOAD_NAME]


def test_bank_import_preview_does_not_keep_a_broken_upload(client):
    page = client.post('/import/bank/preview', data={
        'source': 'edenred_restaurant', 'new_file': (io.BytesIO(b'broken'), EDENRED_UPLOAD_NAME),
    }, content_type='multipart/form-data', follow_redirects=True).get_data(as_text=True)
    assert 'The file was not added.' in page
    assert edenred_folder_entries() == []


def add_rule(db, user_id, pattern, category, is_regex=0, match_field='description'):
    db.execute(
        'INSERT INTO category_rules (user_id, category_id, pattern, match_field, is_regex) VALUES (?, ?, ?, ?, ?)',
        (user_id, category_id(db, user_id, category), pattern, match_field, is_regex),
    )
    db.commit()


def test_rule_amount_range_picks_between_rules(app, db, user_id):
    employer = category_id(db, user_id, 'Groceries')
    other = category_id(db, user_id, 'Housing')
    db.execute(
        'INSERT INTO category_rules (user_id, category_id, pattern, priority, min_amount) VALUES (?, ?, ?, 10, 1000)',
        (user_id, employer, 'employer'),
    )
    db.execute(
        'INSERT INTO category_rules (user_id, category_id, pattern, priority, max_amount) VALUES (?, ?, ?, 0, 1000)',
        (user_id, other, 'employer'),
    )
    db.commit()
    rules = ft.load_category_rules(db, user_id)
    assert ft.auto_categorize_transaction(user_id, 'EMPLOYER', '', rules, amount=1487.55) == employer
    assert ft.auto_categorize_transaction(user_id, 'EMPLOYER', '', rules, amount=Decimal('-100')) == other
    # No known amount: a rule with a range can't match.
    assert ft.auto_categorize_transaction(user_id, 'EMPLOYER', '', rules) is None


def test_regex_rules_are_not_lowercased(app, db, user_id):
    add_rule(db, user_id, r'^\D+$', 'Groceries', is_regex=1)  # lowercased this became \d
    rules = ft.load_category_rules(db, user_id)
    assert ft.auto_categorize_transaction(user_id, 'Supermarket', '', rules) == category_id(db, user_id, 'Groceries')
    assert ft.auto_categorize_transaction(user_id, 'Order 123', '', rules) is None


def test_payee_only_rules_ignore_description(app, db, user_id):
    add_rule(db, user_id, 'netflix', 'Entertainment', match_field='payee')
    rules = ft.load_category_rules(db, user_id)
    assert ft.auto_categorize_transaction(user_id, 'netflix gift card', 'Shop', rules) is None
    assert ft.auto_categorize_transaction(user_id, 'Monthly', 'NETFLIX.COM', rules) == category_id(db, user_id, 'Entertainment')


def test_invalid_regex_rule_is_rejected(client, db, user_id):
    response = client.post('/rules/add', data={
        'pattern': '([unclosed', 'category_id': category_id(db, user_id, 'Groceries'), 'is_regex': 'on',
        'priority': '',
    }, follow_redirects=True)
    assert 'Invalid regular expression' in response.get_data(as_text=True)
    assert db.execute('SELECT COUNT(*) FROM category_rules').fetchone()[0] == 0


def test_deleting_account_removes_its_investments(client, db, user_id):
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'ETF', 1, 10, 10)
    add_operation(db, user_id, account_id, holding_id, 'buy', 10, '2026-01-01')
    db.execute(
        "INSERT INTO investment_valuations (user_id, holding_id, valuation_date, total_value) VALUES (?, ?, '2026-01-02', 10)",
        (user_id, holding_id),
    )
    db.commit()

    client.post(f'/accounts/{account_id}/delete')

    for table in ('investment_holdings', 'investment_operations', 'investment_valuations', 'accounts'):
        assert db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == 0, table


def test_deleting_category_removes_its_rules_and_budgets(client, db, user_id):
    groceries = category_id(db, user_id, 'Groceries')
    add_rule(db, user_id, 'market', 'Groceries')
    db.execute('INSERT INTO budgets (user_id, category_id, amount) VALUES (?, ?, 100)', (user_id, groceries))
    db.commit()

    client.post(f'/categories/{groceries}/delete')

    assert db.execute('SELECT COUNT(*) FROM category_rules').fetchone()[0] == 0
    assert db.execute('SELECT COUNT(*) FROM budgets').fetchone()[0] == 0


@pytest.mark.parametrize('amount', ['abc', 'nan', 'inf', '', '1e999', '-Infinity'])
def test_bad_amount_is_a_message_not_a_crash(client, db, user_id, amount):
    account_id = make_account(db, user_id)
    response = client.post('/transactions/add', data={
        'account_id': account_id, 'transaction_type': 'expense', 'amount': amount, 'date': '2026-01-01',
    }, follow_redirects=True)
    assert response.status_code == 200
    assert 'Amount' in response.get_data(as_text=True)
    assert db.execute('SELECT COUNT(*) FROM transactions').fetchone()[0] == 0


@pytest.mark.parametrize('raw', ['inf', '-inf', 'nan', '1e999', '1.0e999'])
def test_imported_amounts_must_be_finite(raw):
    with pytest.raises(ValueError):
        ft.parse_amount_string(raw)


@pytest.mark.parametrize('raw, expected', [('2.500', 2.5), ('100.000', 100.0), ('-12.30', -12.3), ('1e3', 1000.0),
                                           ('1.234,56', 1234.56), ('12,5', 12.5)])
def test_form_numbers_read_number_inputs_literally(app, raw, expected):
    with app.test_request_context(method='POST', data={'amount': raw}):
        assert ft.form_amount('amount', 'Amount') == expected


def test_huge_investment_quantities_are_a_message(app):
    with pytest.raises(ValueError, match='too large'):
        ft.parse_decimal_field('1e30', 'Quantity', ft.DECIMAL_MONEY_PLACES)


def test_database_backup_is_a_complete_sqlite_file(client, db, user_id, tmp_path):
    make_investment_account(db, user_id)
    response = client.get('/export/database')
    assert response.status_code == 200
    path = tmp_path / 'backup.db'
    path.write_bytes(response.data)

    import sqlite3
    copy = sqlite3.connect(path)
    assert copy.execute("SELECT COUNT(*) FROM accounts WHERE account_type = 'investment'").fetchone()[0] == 1
    assert copy.execute('PRAGMA user_version').fetchone()[0] == len(ft.MIGRATIONS)
    copy.close()


def test_bank_transfer_without_a_category_is_an_internal_transfer(app, db, user_id):
    internal = db.execute(
        "INSERT INTO categories (user_id, name, category_type) VALUES (?, 'Transferencia interna', 'transfer')",
        (user_id,),
    ).lastrowid
    account_id = make_account(db, user_id)
    ft.upsert_bank_transactions(db, user_id, [bank_row(account_id, '-50', transaction_type='transfer')])
    assert db.execute('SELECT category_id FROM transactions').fetchone()[0] == internal


def test_banks_own_category_label_maps_to_the_matching_category(app, db, user_id):
    categories = db.execute('SELECT * FROM categories WHERE user_id = ?', (user_id,)).fetchall()
    groceries = category_id(db, user_id, 'Groceries')
    db.execute("UPDATE categories SET name = 'Alimentación' WHERE id = ?", (groceries,))
    db.commit()
    categories = db.execute('SELECT * FROM categories WHERE user_id = ?', (user_id,)).fetchall()
    found, by_rule = ft.match_import_category(user_id, [], categories, 'Lidl', 'Lidl', 'groceries')
    assert (found, by_rule) == (groceries, False)


def own_transfer_rows(revolut_id, tr_id, revolut_type='transfer', tr_type='income', **tr_overrides):
    """Revolut -> Trade Republic: 500 out of one, 500 into the other, both naming you."""
    revolut = bank_row(revolut_id, '-500', transaction_type=revolut_type, id_transaction='rev_out',
                       description='To Jamie Ángel Sample | Savings', payee='')
    trade_republic = bank_row(tr_id, '500', transaction_type=tr_type, id_transaction='tr_in',
                              description='Incoming transfer from Jamie Angel Sample (ES00)', payee='',
                              date='2026-03-03')
    trade_republic.update(tr_overrides)
    return revolut, trade_republic


def legs(db):
    return {row['id_transaction']: (row['transaction_type'], row['amount'], row['transfer_peer_id'] is not None)
            for row in db.execute('SELECT * FROM transactions')}


def test_an_income_that_is_your_own_transfer_is_paired_with_its_other_leg(app, db, user_id):
    revolut, tr = make_account(db, user_id, 'Revolut'), make_account(db, user_id, 'Trade Republic')
    out_leg, in_leg = own_transfer_rows(revolut, tr)
    ft.upsert_bank_transactions(db, user_id, [out_leg])
    ft.upsert_bank_transactions(db, user_id, [in_leg])
    assert legs(db) == {'rev_out': ('transfer', -500.0, True), 'tr_in': ('transfer', 500.0, True)}
    peers = dict(db.execute('SELECT id, transfer_peer_id FROM transactions').fetchall())
    assert {peers[peer]: peer for peer in peers.values()} == peers


def test_an_expense_imported_after_its_transfer_leg_is_paired_too(app, db, user_id):
    revolut, tr = make_account(db, user_id, 'Revolut'), make_account(db, user_id, 'Trade Republic')
    out_leg, in_leg = own_transfer_rows(revolut, tr, revolut_type='expense', tr_type='transfer')
    ft.upsert_bank_transactions(db, user_id, [in_leg])
    ft.upsert_bank_transactions(db, user_id, [out_leg])
    assert legs(db) == {'rev_out': ('transfer', -500.0, True), 'tr_in': ('transfer', 500.0, True)}


def test_the_same_amount_from_someone_else_stays_income(app, db, user_id):
    revolut, tr = make_account(db, user_id, 'Revolut'), make_account(db, user_id, 'Trade Republic')
    out_leg, in_leg = own_transfer_rows(revolut, tr, description='Bizum payment from: Alex Q. | dinner')
    ft.upsert_bank_transactions(db, user_id, [out_leg, in_leg])
    assert legs(db)['tr_in'] == ('income', 500.0, False)


def test_an_ambiguous_own_transfer_is_left_alone(app, db, user_id):
    revolut, tr = make_account(db, user_id, 'Revolut'), make_account(db, user_id, 'Trade Republic')
    out_leg, in_leg = own_transfer_rows(revolut, tr)
    ft.upsert_bank_transactions(db, user_id, [out_leg, {**out_leg, 'id_transaction': 'rev_out_2'}, in_leg])
    assert legs(db)['tr_in'] == ('income', 500.0, False)


def test_a_reimport_does_not_pair_again_what_you_split(app, db, user_id):
    revolut, tr = make_account(db, user_id, 'Revolut'), make_account(db, user_id, 'Trade Republic')
    out_leg, in_leg = own_transfer_rows(revolut, tr)
    ft.upsert_bank_transactions(db, user_id, [out_leg, in_leg])
    db.execute("UPDATE transactions SET transfer_peer_id = NULL")
    db.execute("UPDATE transactions SET transaction_type = 'income', amount = 500 WHERE id_transaction = 'tr_in'")
    db.commit()
    ft.upsert_bank_transactions(db, user_id, [out_leg, in_leg])
    assert legs(db)['tr_in'] == ('income', 500.0, False)


def test_rule_for_income_does_not_claim_a_parser_marked_transfer_leg(app, db, user_id):
    internal = db.execute(
        "INSERT INTO categories (user_id, name, category_type) VALUES (?, 'Transferencia interna', 'transfer')",
        (user_id,),
    ).lastrowid
    db.execute("INSERT INTO categories (user_id, name, category_type) VALUES (?, 'Promociones', 'income')", (user_id,))
    db.commit()
    add_rule(db, user_id, 'Saveback', 'Promociones')
    account_id = make_account(db, user_id)
    ft.upsert_bank_transactions(db, user_id, [
        bank_row(account_id, '-4.32', description='Fund - Saveback', transaction_type='transfer', id_transaction='tr_1'),
        bank_row(account_id, '5.33', description='Fund - Saveback', transaction_type='income', id_transaction='tr_2'),
    ])
    rows = {r['id_transaction']: r['category_id'] for r in db.execute('SELECT id_transaction, category_id FROM transactions')}
    assert rows['tr_1'] == internal
    assert rows['tr_2'] == category_id(db, user_id, 'Promociones')


def test_zero_amount_rows_are_never_auto_categorized(app, db, user_id):
    add_rule(db, user_id, 'coffee', 'Groceries')
    rules = ft.load_category_rules(db, user_id)
    groceries = category_id(db, user_id, 'Groceries')
    assert ft.auto_categorize_transaction(user_id, 'coffee', '', rules, amount=Decimal('2.00')) == groceries
    assert ft.auto_categorize_transaction(user_id, 'coffee', '', rules, amount=Decimal('0.00')) is None
    categories = db.execute('SELECT * FROM categories WHERE user_id = ?', (user_id,)).fetchall()
    assert ft.match_import_category(user_id, rules, categories, 'coffee', '', 'Groceries', amount=Decimal('0')) == (None, False)
