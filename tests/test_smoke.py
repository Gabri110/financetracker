"""Every main page renders, and the basic add-account/add-transaction flow works."""
from datetime import datetime

import pytest

import app as ft
from tests.helpers import make_account, make_investment_account

PAGES = [
    '/dashboard', '/accounts', '/accounts/add', '/transactions', '/transactions/add',
    '/categories', '/categories/add', '/rules', '/rules/add', '/budgets', '/budgets/add',
    '/reports', '/options', '/investments', '/import', '/import/bank', '/import/mintos', '/sync',
    '/clear',
]


@pytest.mark.parametrize('path', PAGES)
def test_page_renders(client, path):
    response = client.get(path)
    assert response.status_code == 200, path


def test_empty_fields_are_not_rendered_as_none(client, db, user_id):
    account_id = make_account(db, user_id)
    transaction_id = db.execute(
        '''INSERT INTO transactions (user_id, account_id, transaction_type, amount, date)
           VALUES (?, ?, 'expense', 5, '2026-01-10')''',
        (user_id, account_id),
    ).lastrowid
    investment_account = make_investment_account(db, user_id)
    holding_id = db.execute(
        '''INSERT INTO investment_holdings (user_id, account_id, asset_name, asset_class, currency, quantity, avg_cost, current_price)
           VALUES (?, ?, 'Old fund', 'ETF', 'EUR', 1, 1, 1)''',
        (user_id, investment_account),
    ).lastrowid  # ticker and isin NULL, like holdings created before those columns
    db.commit()

    for path in (f'/transactions/{transaction_id}/edit', f'/investments/holdings/{holding_id}/edit', '/clear'):
        html = client.get(path).get_data(as_text=True)
        assert '="None"' not in html and '>None</textarea>' not in html, path


def test_migration_clears_none_saved_by_the_old_forms(app, db, user_id):
    account_id = make_account(db, user_id)
    db.execute(
        '''INSERT INTO transactions (user_id, account_id, transaction_type, amount, payee, description, date)
           VALUES (?, ?, 'expense', 5, 'None', 'None', '2026-01-10'), (?, ?, 'expense', 6, 'Nonesuch', 'ok', '2026-01-11')''',
        (user_id, account_id, user_id, account_id),
    )
    investment_account = make_investment_account(db, user_id)
    db.execute(
        '''INSERT INTO investment_holdings (user_id, account_id, asset_name, ticker, isin, asset_class, currency, quantity, avg_cost, current_price)
           VALUES (?, ?, 'Fund', 'NONE', 'NONE', 'IF', 'EUR', 1, 1, 1)''',
        (user_id, investment_account),
    )
    db.commit()
    db.execute(f'PRAGMA user_version = {ft.MIGRATIONS.index(ft.migrate_clear_none_text)}')
    ft.run_migrations(db)
    assert sorted(tuple(r) for r in db.execute('SELECT payee, description FROM transactions')) == [
        ('', ''), ('Nonesuch', 'ok'),
    ]
    assert tuple(db.execute('SELECT ticker, isin FROM investment_holdings').fetchone()) == ('', '')


def test_chart_data_is_json(client, db, user_id):
    account_id = make_account(db, user_id)
    client.post('/transactions/add', data={
        'account_id': account_id, 'transaction_type': 'expense', 'amount': '12.5',
        'category_id': db.execute("SELECT id FROM categories WHERE name = 'Groceries'").fetchone()['id'],
        'description': 'Food', 'payee': '', 'date': datetime.now().strftime('%Y-%m-%d'),
    })
    html = client.get('/dashboard').get_data(as_text=True)
    assert 'expenses: [12.5],' in html


def test_login_required(app):
    response = app.test_client().get('/dashboard')
    assert response.status_code == 302
    assert '/login' in response.headers['Location']


def test_add_account_and_transaction_updates_balance(client, db, user_id):
    client.post('/accounts/add', data={
        'name': 'Main', 'account_type': 'checking', 'initial_balance': '100', 'currency': 'EUR',
    })
    account_id = db.execute('SELECT id FROM accounts WHERE user_id = ?', (user_id,)).fetchone()['id']
    client.post('/transactions/add', data={
        'account_id': account_id, 'transaction_type': 'expense', 'amount': '30.50',
        'description': 'Groceries', 'payee': 'Shop', 'date': '2026-01-15',
    })

    page = client.get('/accounts').get_data(as_text=True)
    assert '69.50' in page


def test_transactions_are_paginated(client, db, user_id):
    account_id = db.execute(
        "INSERT INTO accounts (user_id, name, account_type, currency) VALUES (?, 'Main', 'checking', 'EUR')",
        (user_id,),
    ).lastrowid
    db.executemany(
        '''INSERT INTO transactions (user_id, account_id, transaction_type, amount, description, date)
           VALUES (?, ?, 'expense', 1, ?, '2026-01-01')''',
        [(user_id, account_id, f'row {n}') for n in range(150)],
    )
    db.commit()

    first = client.get('/transactions').get_data(as_text=True)
    second = client.get('/transactions?page=2').get_data(as_text=True)
    assert 'Showing 100 of 150' in first and 'Page 1 of 2' in first
    assert 'Showing 50 of 150' in second


def test_category_dropdowns_render_groups(client, db, user_id):
    page = client.get('/rules/add').get_data(as_text=True)
    assert '<optgroup label="Income">' in page and '<optgroup label="Transfers">' in page
    assert 'Groceries' in page


def test_transactions_can_be_filtered_to_uncategorized(client, db, user_id):
    account_id = make_account(db, user_id)
    category = db.execute('SELECT id FROM categories WHERE user_id = ? LIMIT 1', (user_id,)).fetchone()['id']
    for payee, cat in (('NoCategoryShop', None), ('CategorizedShop', category)):
        db.execute(
            "INSERT INTO transactions (user_id, account_id, category_id, transaction_type, amount, payee, date) "
            "VALUES (?, ?, ?, 'expense', 5, ?, '2026-03-02')", (user_id, account_id, cat, payee))
    db.commit()
    html = client.get('/transactions?category_id=none').get_data(as_text=True)
    assert 'NoCategoryShop' in html and 'CategorizedShop' not in html
