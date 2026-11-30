"""Every main page renders, and the basic add-account/add-transaction flow works."""
from datetime import datetime

import pytest

import app as ft
from tests.helpers import make_account, make_investment_account

PAGES = [
    '/dashboard', '/accounts', '/accounts/add', '/transactions', '/transactions/add',
    '/categories', '/categories/add', '/rules', '/rules/add', '/budgets', '/budgets/add',
    '/reports', '/options', '/investments', '/import', '/sync',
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


def test_category_can_be_changed_from_the_transactions_list(client, db, user_id):
    account_id = make_account(db, user_id)
    category = db.execute('SELECT id FROM categories WHERE user_id = ? LIMIT 1', (user_id,)).fetchone()['id']
    tid = db.execute(
        "INSERT INTO transactions (user_id, account_id, transaction_type, amount, payee, date) "
        "VALUES (?, ?, 'expense', 5, 'Shop', '2026-03-02')", (user_id, account_id)).lastrowid
    db.commit()
    response = client.post(f'/transactions/{tid}/category?category_id=none', data={'category_id': category})
    assert response.status_code == 302 and 'category_id=none' in response.headers['Location']
    assert db.execute('SELECT category_id FROM transactions WHERE id = ?', (tid,)).fetchone()[0] == category
    client.post(f'/transactions/{tid}/category', data={'category_id': ''})
    assert db.execute('SELECT category_id FROM transactions WHERE id = ?', (tid,)).fetchone()[0] is None


def test_category_can_be_changed_on_several_transactions_at_once(client, db, user_id):
    account_id = make_account(db, user_id)
    other_account = make_account(db, user_id, name='Savings')
    category = db.execute('SELECT id FROM categories WHERE user_id = ? LIMIT 1', (user_id,)).fetchone()['id']

    def insert(account, trans_type, amount):
        return db.execute(
            "INSERT INTO transactions (user_id, account_id, transaction_type, amount, payee, date) "
            "VALUES (?, ?, ?, ?, 'Shop', '2026-03-02')", (user_id, account, trans_type, amount)).lastrowid

    first, second, untouched = insert(account_id, 'expense', 5), insert(account_id, 'expense', 7), insert(account_id, 'expense', 9)
    out_leg, in_leg = insert(account_id, 'transfer', -20), insert(other_account, 'transfer', 20)
    db.execute('UPDATE transactions SET transfer_peer_id = ? WHERE id = ?', (in_leg, out_leg))
    db.execute('UPDATE transactions SET transfer_peer_id = ? WHERE id = ?', (out_leg, in_leg))
    db.commit()

    def categories():
        return dict(db.execute('SELECT id, category_id FROM transactions').fetchall())

    response = client.post('/transactions/category?page=2', data={
        'category_id': category, 'transaction_ids': [first, second, out_leg, 99999]})
    assert response.status_code == 302 and 'page=2' in response.headers['Location']
    assert categories() == {first: category, second: category, untouched: None, out_leg: category, in_leg: category}

    client.post('/transactions/category', data={'category_id': 'none', 'transaction_ids': [first, in_leg]})
    assert categories() == {first: None, second: category, untouched: None, out_leg: None, in_leg: None}

    client.post('/transactions/category', data={'category_id': category})  # nothing ticked: no change
    assert categories()[first] is None


def test_expense_categories_get_a_spending_group(client, db, user_id):
    def group(name):
        return db.execute('SELECT expense_group FROM categories WHERE user_id = ? AND name = ?',
                          (user_id, name)).fetchone()[0]

    # The default expense categories come with one.
    assert group('Housing') == 'fixed' and group('Groceries') == 'optimizable' and group('Dining Out') == 'discretionary'
    client.post('/categories/add', data={'name': 'Rent', 'category_type': 'expense', 'expense_group': 'fixed'})
    client.post('/categories/add', data={'name': 'Bonus', 'category_type': 'income', 'expense_group': 'fixed'})
    client.post('/categories/add', data={'name': 'Odd', 'category_type': 'expense', 'expense_group': 'nonsense'})
    assert (group('Rent'), group('Bonus'), group('Odd')) == ('fixed', None, None)

    rent = db.execute("SELECT id FROM categories WHERE user_id = ? AND name = 'Rent'", (user_id,)).fetchone()[0]
    response = client.post(f'/categories/{rent}/group', data={'expense_group': 'discretionary'})
    assert response.status_code == 302 and response.headers['Location'].endswith(f'/categories#category-{rent}')
    assert group('Rent') == 'discretionary'
    client.post(f'/categories/{rent}/group', data={'expense_group': 'nonsense'})
    assert group('Rent') == 'discretionary'
    client.post(f'/categories/{rent}/group', data={'expense_group': ''})
    assert group('Rent') is None

    bonus = db.execute("SELECT id FROM categories WHERE user_id = ? AND name = 'Bonus'", (user_id,)).fetchone()[0]
    client.post(f'/categories/{bonus}/group', data={'expense_group': 'fixed'})
    assert group('Bonus') is None

    page = client.get('/categories').get_data(as_text=True)
    assert '2 expense categories have no group yet' in page
    assert f'id="category-{rent}"' in page and 'aria-label="Spending group of Rent"' in page

    client.post(f'/categories/{rent}/edit', data={'name': 'Rent', 'category_type': 'expense', 'expense_group': 'optimizable'})
    assert group('Rent') == 'optimizable'
    assert 'value="optimizable" selected' in client.get(f'/categories/{rent}/edit').get_data(as_text=True)
    client.post(f'/categories/{rent}/edit', data={'name': 'Rent', 'category_type': 'income', 'expense_group': 'optimizable'})
    assert group('Rent') is None  # only expense categories have one


def clear_page_keys(client):
    """{key: category name} as the Clear page's buttons carry them."""
    import re
    html = client.get('/clear').get_data(as_text=True)
    buttons = re.findall(r'data-category-name="([^"]+)"\s+data-shortcut="(\d)"', html)
    return {int(key): name for name, key in buttons}


def test_clear_page_keys_can_be_reassigned(client, db, user_id):
    account_id = make_account(db, user_id)
    db.execute('DELETE FROM categories WHERE user_id = ?', (user_id,))
    names = [f'Expense {number:02d}' for number in range(1, 12)]
    ids = {name: db.execute(
        "INSERT INTO categories (user_id, name, category_type) VALUES (?, ?, 'expense')", (user_id, name),
    ).lastrowid for name in names}
    transfer_id = db.execute(
        "INSERT INTO categories (user_id, name, category_type) VALUES (?, 'Own accounts', 'transfer')", (user_id,),
    ).lastrowid
    db.execute(
        '''INSERT INTO transactions (user_id, account_id, transaction_type, amount, date)
           VALUES (?, ?, 'expense', 5, '2026-01-10')''',
        (user_id, account_id),
    )
    db.commit()

    # Without anything saved: the first nine expense categories by name.
    assert clear_page_keys(client) == {key: names[key - 1] for key in range(1, 10)}

    # A category without a key takes key 8; the one that had it is left without.
    client.post('/clear/shortcut', data={'key': '8', 'category_id': ids['Expense 11']})
    keys = clear_page_keys(client)
    assert keys[8] == 'Expense 11' and 'Expense 08' not in keys.values()
    assert [keys[key] for key in (1, 7, 9)] == ['Expense 01', 'Expense 07', 'Expense 09']

    # A category that already has a key swaps with the one it replaces.
    client.post('/clear/shortcut', data={'key': '1', 'category_id': ids['Expense 11']})
    keys = clear_page_keys(client)
    assert keys[1] == 'Expense 11' and keys[8] == 'Expense 01'

    # Refused: a key out of range, a transfer category, another user's id.
    for data in ({'key': '0', 'category_id': ids['Expense 02']}, {'key': '2', 'category_id': transfer_id},
                 {'key': '2', 'category_id': 99999}, {'key': 'x', 'category_id': ''}):
        client.post('/clear/shortcut', data=data)
    assert clear_page_keys(client) == keys

    # A deleted category frees its key for the next expense category without one.
    db.execute('DELETE FROM categories WHERE id = ?', (ids['Expense 11'],))
    db.commit()
    assert clear_page_keys(client)[1] == 'Expense 08'
