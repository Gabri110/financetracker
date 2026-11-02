"""Account balances: opening balance + income - expense + signed transfers."""
import io
import sqlite3
import threading
import time
from decimal import Decimal

import pytest

import app as ft
from tests.helpers import make_account, make_investment_account


def balance(db, user_id, account_id):
    return round(ft.get_account_current_balance(db, user_id, account_id), 2)


def rows(db, sql='SELECT account_id, transaction_type, amount, transfer_peer_id FROM transactions ORDER BY id'):
    return [tuple(r) for r in db.execute(sql).fetchall()]


def add(client, **form):
    data = {'transaction_type': 'expense', 'amount': '10', 'description': '', 'payee': '', 'date': '2026-02-01'}
    data.update(form)
    return client.post('/transactions/add', data=data)


def test_opening_balance_is_not_a_transaction(client, db, user_id):
    client.post('/accounts/add', data={
        'name': 'Main', 'account_type': 'checking', 'initial_balance': '250', 'currency': 'EUR',
    })
    account_id = db.execute('SELECT id FROM accounts').fetchone()['id']

    assert db.execute('SELECT COUNT(*) FROM transactions').fetchone()[0] == 0
    assert balance(db, user_id, account_id) == 250
    assert 'EUR 250.00' in client.get('/accounts').get_data(as_text=True)


def test_edit_account_sets_opening_or_current_balance(client, db, user_id):
    account_id = make_account(db, user_id)
    add(client, account_id=account_id, amount='40')
    form = {'name': 'Main', 'account_type': 'checking', 'currency': 'EUR'}

    client.post(f'/accounts/{account_id}/edit', data={**form, 'opening_balance': '100'})
    assert balance(db, user_id, account_id) == 60

    # "Set the current balance": the opening balance moves, no transaction is added.
    client.post(f'/accounts/{account_id}/edit', data={
        **form, 'change_current_balance': 'on', 'target_current_balance': '1000',
    })
    assert balance(db, user_id, account_id) == 1000
    assert db.execute('SELECT opening_balance FROM accounts').fetchone()[0] == 1040
    assert db.execute('SELECT COUNT(*) FROM transactions').fetchone()[0] == 1


def test_transfer_between_own_accounts_moves_money(client, db, user_id):
    checking = make_account(db, user_id, name='Checking')
    savings = make_account(db, user_id, name='Savings')

    add(client, account_id=checking, transaction_type='transfer', amount='300', to_account_id=savings)

    assert balance(db, user_id, checking) == -300
    assert balance(db, user_id, savings) == 300
    out_leg, in_leg = db.execute('SELECT id, transfer_peer_id FROM transactions ORDER BY id').fetchall()
    assert (out_leg['transfer_peer_id'], in_leg['transfer_peer_id']) == (in_leg['id'], out_leg['id'])
    # Not income or expense: monthly totals stay empty.
    assert db.execute("SELECT COUNT(*) FROM transactions WHERE transaction_type != 'transfer'").fetchone()[0] == 0


def test_transfer_across_currencies_converts_when_blank(client, db, user_id):
    usd = make_account(db, user_id, name='USD', currency='USD')
    eur = make_account(db, user_id, name='EUR', currency='EUR')
    client.get('/dashboard')  # loads the (stubbed) ECB rates

    add(client, account_id=usd, transaction_type='transfer', amount='100', to_account_id=eur)
    add(client, account_id=usd, transaction_type='transfer', amount='50', to_account_id=eur, to_amount='44')

    assert balance(db, user_id, usd) == -150
    assert balance(db, user_id, eur) == 134  # 100 USD at 0.9 + 44


def test_deleting_an_account_unlinks_the_other_transfer_leg(client, db, user_id):
    checking = make_account(db, user_id, name='Checking')
    savings = make_account(db, user_id, name='Savings', account_type='savings')
    add(client, account_id=checking, transaction_type='transfer', amount='300', to_account_id=savings)

    client.post(f'/accounts/{savings}/delete')

    assert rows(db) == [(checking, 'transfer', -300.0, None)]
    assert balance(db, user_id, checking) == -300
    remaining = db.execute('SELECT id FROM transactions').fetchone()['id']
    client.post(f'/transactions/{remaining}/delete')
    assert rows(db) == []


def test_cross_currency_transfer_without_a_rate_is_refused(client, db, user_id):
    eur = make_account(db, user_id, name='EUR', currency='EUR')
    yen = make_account(db, user_id, name='JPY', currency='JPY')  # the stubbed ECB has no JPY rate

    response = add(client, account_id=eur, transaction_type='transfer', amount='100', to_account_id=yen)
    assert response.status_code == 302
    assert db.execute('SELECT COUNT(*) FROM transactions').fetchone()[0] == 0

    add(client, account_id=eur, transaction_type='transfer', amount='100', to_account_id=yen, to_amount='16000')
    assert balance(db, user_id, yen) == 16000


def test_transfer_to_untracked_account_is_one_outgoing_leg(client, db, user_id):
    account_id = make_account(db, user_id)
    add(client, account_id=account_id, transaction_type='transfer', amount='25', to_account_id='')
    assert rows(db) == [(account_id, 'transfer', -25.0, None)]


def test_transfer_to_same_account_is_refused(client, db, user_id):
    account_id = make_account(db, user_id)
    add(client, account_id=account_id, transaction_type='transfer', amount='25', to_account_id=account_id)
    assert rows(db) == []


def test_editing_and_deleting_a_linked_leg_updates_both(client, db, user_id):
    checking = make_account(db, user_id, name='Checking')
    savings = make_account(db, user_id, name='Savings')
    add(client, account_id=checking, transaction_type='transfer', amount='300', to_account_id=savings)
    in_leg = db.execute('SELECT id FROM transactions WHERE account_id = ?', (savings,)).fetchone()['id']

    client.post(f'/transactions/{in_leg}/edit', data={
        'account_id': savings, 'transaction_type': 'transfer', 'amount': '120',
        'description': 'Moved', 'payee': '', 'date': '2026-02-03',
    })
    assert (balance(db, user_id, checking), balance(db, user_id, savings)) == (-120, 120)
    assert {r[0] for r in db.execute('SELECT date FROM transactions')} == {'2026-02-03'}

    client.post(f'/transactions/{in_leg}/delete')
    assert rows(db) == []


def test_marking_a_row_as_transfer_keeps_its_direction(client, db, user_id):
    account_id = make_account(db, user_id)
    add(client, account_id=account_id, transaction_type='expense', amount='80')
    transaction_id = db.execute('SELECT id FROM transactions').fetchone()['id']

    page = client.get(f'/transactions/{transaction_id}/edit').get_data(as_text=True)
    assert 'id="direction_out" value="out" checked' in page

    client.post(f'/transactions/{transaction_id}/edit', data={
        'account_id': account_id, 'transaction_type': 'transfer', 'transfer_direction': 'out',
        'amount': '80', 'description': '', 'payee': '', 'date': '2026-02-01',
    })
    assert rows(db) == [(account_id, 'transfer', -80.0, None)]
    assert balance(db, user_id, account_id) == -80


def test_imported_transfers_keep_their_sign(app, db, user_id):
    account_id = make_account(db, user_id)

    def bank_row(id_transaction, amount, transaction_type):
        return {
            'account_id': account_id, 'category_text': '', 'description': '', 'payee': '',
            'transaction_type': transaction_type, 'amount': Decimal(amount), 'date': '2026-03-01',
            'id_transaction': id_transaction, 'legacy_id': None,
        }

    ft.upsert_bank_transactions(db, user_id, [
        bank_row('rev_salary', '1000', 'income'),
        bank_row('rev_vault_out', '-200', 'transfer'),  # vault move: both legs in the same account
        bank_row('rev_vault_in', '200', 'transfer'),
        bank_row('rev_fund', '-300', 'transfer'),  # to a money-market fund outside the account
    ])
    db.commit()
    assert balance(db, user_id, account_id) == 700

    # Old rows stored the transfer unsigned; a re-import restores the direction.
    db.execute("UPDATE transactions SET amount = 300 WHERE id_transaction = 'rev_fund'")
    ft.upsert_bank_transactions(db, user_id, [bank_row('rev_fund', '-300', 'transfer')])
    db.commit()
    assert balance(db, user_id, account_id) == 700


def test_migration_folds_synthetic_balance_rows(app, db, user_id):
    opened = db.execute(
        "INSERT INTO accounts (user_id, name, account_type, currency, balance) VALUES (?, 'A', 'checking', 'EUR', 500)",
        (user_id,),
    ).lastrowid
    adjusted = make_account(db, user_id, name='B')
    db.executemany(
        '''INSERT INTO transactions (user_id, account_id, transaction_type, amount, description, payee, date)
           VALUES (?, ?, ?, ?, ?, ?, '2026-01-01')''',
        [
            (user_id, opened, 'income', 500, 'Opening Balance', None),
            (user_id, adjusted, 'expense', 30, 'Balance Adjustment', 'System Adjustment'),
            (user_id, adjusted, 'income', 70, 'Opening Balance', None),  # doesn't match B's balance: real row
            (user_id, adjusted, 'expense', 5, 'Coffee', 'Cafe'),
        ],
    )

    ft.migrate_opening_balances_and_transfer_legs(db)

    assert [tuple(r) for r in db.execute('SELECT name, opening_balance FROM accounts ORDER BY name')] == [
        ('A', 500.0), ('B', -30.0),
    ]
    assert sorted(r[0] for r in db.execute('SELECT description FROM transactions')) == ['Coffee', 'Opening Balance']
    assert (balance(db, user_id, opened), balance(db, user_id, adjusted)) == (500, 35)


def database_at_version_6_with_an_opening_balance_row(db, user_id):
    account_id = db.execute(
        "INSERT INTO accounts (user_id, name, account_type, currency, balance) VALUES (?, 'A', 'checking', 'EUR', 500)",
        (user_id,),
    ).lastrowid
    db.execute(
        '''INSERT INTO transactions (user_id, account_id, transaction_type, amount, description, date)
           VALUES (?, ?, 'income', 500, 'Opening Balance', '2026-01-01')''',
        (user_id, account_id),
    )
    db.commit()
    db.execute('PRAGMA user_version = 6')
    return account_id


def test_concurrent_migrations_fold_the_opening_balance_once(app, db, user_id, monkeypatch):
    account_id = database_at_version_6_with_an_opening_balance_row(db, user_id)
    fold = ft.MIGRATIONS[6]

    def slow_fold(connection):
        fold(connection)
        time.sleep(0.3)  # a wide window for the other worker

    monkeypatch.setattr(ft, 'MIGRATIONS', [*ft.MIGRATIONS[:6], slow_fold])
    barrier = threading.Barrier(2)
    errors = []

    def worker():
        connection = sqlite3.connect(app.config['DATABASE'], timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            barrier.wait()
            ft.run_migrations(connection)
        except Exception as exc:  # surfaced below
            errors.append(exc)
        finally:
            connection.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert db.execute('SELECT opening_balance FROM accounts WHERE id = ?', (account_id,)).fetchone()[0] == 500
    assert db.execute('PRAGMA user_version').fetchone()[0] == len(ft.MIGRATIONS)


def test_a_failed_migration_is_rolled_back_and_retried_later(app, db, user_id, monkeypatch):
    account_id = database_at_version_6_with_an_opening_balance_row(db, user_id)
    fold = ft.MIGRATIONS[6]

    def failing_fold(connection):
        fold(connection)
        raise RuntimeError('disk full')

    monkeypatch.setattr(ft, 'MIGRATIONS', [*ft.MIGRATIONS[:6], failing_fold])
    with pytest.raises(RuntimeError):
        ft.run_migrations(db)
    assert db.execute('PRAGMA user_version').fetchone()[0] == 6
    assert db.execute("SELECT COUNT(*) FROM transactions WHERE description = 'Opening Balance'").fetchone()[0] == 1

    monkeypatch.setattr(ft, 'MIGRATIONS', [*ft.MIGRATIONS[:6], fold])
    ft.run_migrations(db)
    assert db.execute('SELECT opening_balance FROM accounts WHERE id = ?', (account_id,)).fetchone()[0] == 500


def test_backup_round_trips_opening_balance_and_transfers(client, app, db, user_id, monkeypatch):
    client.post('/accounts/add', data={
        'name': 'Main', 'account_type': 'checking', 'initial_balance': '100', 'currency': 'EUR',
    })
    main = db.execute('SELECT id FROM accounts').fetchone()['id']
    savings = make_account(db, user_id, name='Savings', account_type='savings')
    add(client, account_id=main, transaction_type='transfer', amount='40', to_account_id=savings)
    payload = client.get('/export/full.zip').data

    monkeypatch.setitem(app.config, 'REGISTRATION_ENABLED', True)
    other = app.test_client()
    other.post('/register', data={'username': 'b', 'email': 'b@example.com',
                                  'password': 'secret123', 'confirm_password': 'secret123'})
    other.post('/login', data={'username': 'b', 'password': 'secret123'})
    other.post('/import/full', data={'package_file': (io.BytesIO(payload), 'backup.zip')},
               content_type='multipart/form-data')

    other_id = db.execute("SELECT id FROM users WHERE username = 'b'").fetchone()['id']
    restored = {
        row['name']: balance(db, other_id, row['id'])
        for row in db.execute('SELECT id, name FROM accounts WHERE user_id = ?', (other_id,))
    }
    assert restored == {'Main': 60, 'Savings': 40}


def test_hidden_account_is_left_off_the_dashboard(client, db, user_id):
    make_account(db, user_id, name='Visible Bank')
    old = make_account(db, user_id, name='Old Bank')
    client.post(f'/accounts/{old}/edit', data={
        'name': 'Old Bank', 'account_type': 'checking', 'currency': 'EUR',
        'opening_balance': '0', 'hidden_from_dashboard': 'on',
    })
    page = client.get('/dashboard').get_data(as_text=True)
    assert 'Visible Bank' in page
    assert 'Old Bank' not in page
    assert 'Old Bank' in client.get('/accounts').get_data(as_text=True)


def test_hidden_accounts_are_listed_last(client, db, user_id):
    old = make_account(db, user_id, name='Aardvark Old Bank')
    make_account(db, user_id, name='Zebra Bank')
    client.post(f'/accounts/{old}/edit', data={
        'name': 'Aardvark Old Bank', 'account_type': 'checking', 'currency': 'EUR',
        'opening_balance': '0', 'hidden_from_dashboard': 'on',
    })
    page = client.get('/accounts').get_data(as_text=True)
    assert page.index('Zebra Bank') < page.index('Closed / hidden') < page.index('Aardvark Old Bank')


def test_investment_portfolios_only_show_on_investments(client, db, user_id):
    make_investment_account(db, user_id, name='Broker Portfolio')
    # An 'investment'-typed account that isn't a portfolio is a cash account like any other.
    make_account(db, user_id, name='Cash In USD', currency='USD', account_type='investment')

    for path in ('/accounts', '/dashboard'):
        page = client.get(path).get_data(as_text=True)
        assert 'Cash In USD' in page and 'Broker Portfolio' not in page, path
    assert 'Broker Portfolio' in client.get('/investments').get_data(as_text=True)


def test_zero_balance_has_no_sign_or_colour(client, db, user_id):
    assert ft.format_currency(-0.001, 'EUR') == '€0.00'
    assert [ft.balance_class(v) for v in (12, -0.004, 0, -3)] == ['text-success', '', '', 'text-danger']

    account_id = make_account(db, user_id, name='Empty')
    add(client, account_id=account_id, transaction_type='income', amount='10.10')
    add(client, account_id=account_id, transaction_type='expense', amount='10.10')
    page = client.get('/accounts').get_data(as_text=True)
    assert 'fs-3 fw-bold ">\n                        EUR 0.00' in page
    assert '-0.00' not in page
