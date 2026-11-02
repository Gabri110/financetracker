"""Overview and Income & Spending figures: monthly averages, savings, categories, and the
investment summary with its daily history."""
from datetime import datetime

import pytest

import app as ft
from tests.helpers import make_account, make_holding, make_investment_account

YEAR = datetime.now().year
CURRENT = datetime.now().strftime('%Y-%m')


def add_tx(db, user_id, account_id, transaction_type, amount, month, category_id=None):
    db.execute(
        '''INSERT INTO transactions (user_id, account_id, category_id, transaction_type, amount, date)
           VALUES (?, ?, ?, ?, ?, ?)''',
        (user_id, account_id, category_id, transaction_type, amount, f'{month}-15'),
    )
    db.commit()


def add_category(db, user_id, name, category_type):
    category_id = db.execute(
        'INSERT INTO categories (user_id, name, category_type) VALUES (?, ?, ?)', (user_id, name, category_type),
    ).lastrowid
    db.commit()
    return category_id


def test_averages_use_complete_months_with_empty_ones_as_zero(client, db, user_id):
    account_id = make_account(db, user_id)
    add_tx(db, user_id, account_id, 'income', 3000, ft.shift_month(CURRENT, -3))
    add_tx(db, user_id, account_id, 'expense', 1000, ft.shift_month(CURRENT, -3))
    add_tx(db, user_id, account_id, 'expense', 500, ft.shift_month(CURRENT, -1))
    # The month in progress shows in the chart but stays out of the averages.
    add_tx(db, user_id, account_id, 'income', 9999, CURRENT)

    period = ft.cash_flow_period(db, user_id, '12m', CURRENT)
    assert period['months'] == ft.month_span(ft.shift_month(CURRENT, -3), ft.shift_month(CURRENT, -1))
    assert period['chart_months'] == period['months'] + [CURRENT]

    chart = ft.monthly_cash_flow(db, user_id, 'EUR', period['chart_months'])
    assert [row['expenses'] for row in chart] == [1000, 0, 500, 0]
    summary = ft.cash_flow_summary([row for row in chart if row['month'] in period['months']])
    assert (summary['income'], summary['expenses'], summary['savings']) == (3000, 1500, 1500)
    assert (summary['avg_income'], summary['avg_expenses'], summary['avg_savings']) == (1000, 500, 500)
    assert summary['savings_rate'] == 50


def test_transfers_are_neither_income_nor_spending(client, db, user_id):
    account_id = make_account(db, user_id)
    month = ft.shift_month(CURRENT, -1)
    food = add_category(db, user_id, 'Food Test', 'expense')
    moves = add_category(db, user_id, 'Pocket Moves', 'transfer')
    add_tx(db, user_id, account_id, 'transfer', -200, month)
    # Booked as an expense, but under a transfer category: money moved, not spent.
    add_tx(db, user_id, account_id, 'expense', 100, month, moves)
    add_tx(db, user_id, account_id, 'income', 100, month, moves)
    add_tx(db, user_id, account_id, 'expense', 60, month, food)
    add_tx(db, user_id, account_id, 'expense', 40, month)

    [row] = ft.monthly_cash_flow(db, user_id, 'EUR', [month])
    assert (row['income'], row['expenses']) == (0, 100)
    categories = ft.category_totals(db, user_id, 'EUR', [ft.shift_month(month, -1), month])
    assert [(c['name'], c['total'], c['monthly_avg'], c['share_pct']) for c in categories] == [
        ('Food Test', 60, 30, 60), ('Uncategorized', 40, 20, 40),
    ]
    assert ft.category_totals(db, user_id, 'EUR', [month], 'income') == []


def test_refunds_net_against_their_category(client, db, user_id):
    account_id = make_account(db, user_id)
    month = ft.shift_month(CURRENT, -1)
    home = add_category(db, user_id, 'Home Test', 'expense')
    friends = add_category(db, user_id, 'Friends Test', 'expense')
    salary = add_category(db, user_id, 'Salary Test', 'income')
    add_tx(db, user_id, account_id, 'expense', 900, month, home)
    add_tx(db, user_id, account_id, 'income', 450, month, home)  # flatmate's share
    add_tx(db, user_id, account_id, 'income', 30, month, friends)  # paid back a past dinner
    add_tx(db, user_id, account_id, 'income', 2000, month, salary)
    add_tx(db, user_id, account_id, 'expense', 100, month, salary)  # clawback
    add_tx(db, user_id, account_id, 'income', 5, month)  # uncategorized: by its own type

    [row] = ft.monthly_cash_flow(db, user_id, 'EUR', [month])
    # Savings stay what the account shows: 2,355 in, 1,000 out.
    assert (row['income'], row['expenses'], row['savings']) == (1905, 420, 1485)
    assert [(c['name'], c['total']) for c in ft.category_totals(db, user_id, 'EUR', [month])] == [
        ('Home Test', 450), ('Friends Test', -30),
    ]
    assert [(c['name'], c['total']) for c in ft.category_totals(db, user_id, 'EUR', [month], 'income')] == [
        ('Salary Test', 1900), ('Uncategorized', 5),
    ]

    db.execute('INSERT INTO budgets (user_id, category_id, amount) VALUES (?, ?, 500)', (user_id, home))
    db.commit()
    page = client.get(f'/budgets?month={month}').get_data(as_text=True)
    assert '€450.00 / €500.00' in page


def test_years_average_their_complete_months(client, db, user_id):
    account_id = make_account(db, user_id)
    add_tx(db, user_id, account_id, 'expense', 100, f'{YEAR - 1}-11')
    add_tx(db, user_id, account_id, 'expense', 300, f'{YEAR - 1}-12')
    add_tx(db, user_id, account_id, 'income', 1000, f'{YEAR - 1}-12')

    this_year, last_year = ft.yearly_cash_flow(db, user_id, 'EUR', CURRENT)
    assert this_year['year'] == str(YEAR) and last_year['year'] == str(YEAR - 1)
    # The data starts in November: two months, not twelve.
    assert (last_year['months'], last_year['partial']) == (2, True)
    assert (last_year['avg_expenses'], last_year['avg_income'], last_year['savings']) == (200, 500, 600)
    assert this_year['months'] == max(datetime.now().month - 1, 1)

    period = ft.cash_flow_period(db, user_id, str(YEAR - 1), CURRENT)
    assert period['months'] == period['chart_months'] == [f'{YEAR - 1}-11', f'{YEAR - 1}-12']
    assert ft.cash_flow_period(db, user_id, 'nonsense', CURRENT)['key'] == '12m'


def test_top_categories_gather_the_rest_as_other():
    categories = [{'name': str(n), 'icon': '', 'color': '', 'total': n, 'monthly_avg': n, 'share_pct': n}
                  for n in (40, 30, 20, 10)]
    top = ft.top_categories(categories, 3)
    assert [(c['name'], c['total']) for c in top] == [('40', 40), ('30', 30), ('Other', 30)]
    assert ft.top_categories(categories, 4) == categories


def test_income_and_spending_pages_render(client, db, user_id):
    account_id = make_account(db, user_id)
    add_tx(db, user_id, account_id, 'expense', 25, f'{YEAR - 1}-06', add_category(db, user_id, 'Books', 'expense'))
    page = client.get(f'/reports?period={YEAR - 1}').get_data(as_text=True)
    assert 'Books' in page and 'By year' in page
    page = client.get('/reports?period=nonsense').get_data(as_text=True)
    assert 'active" href="/reports?period=12m"' in page


def test_portfolio_history_is_one_row_a_day(client, db, user_id):
    client.get('/dashboard')
    assert db.execute('SELECT COUNT(*) FROM portfolio_history').fetchone()[0] == 0

    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'ETF', 10, 100, 110)
    client.get('/dashboard')
    db.execute('UPDATE investment_holdings SET current_price = 120 WHERE id = ?', (holding_id,))
    db.commit()
    client.get('/investments')

    rows = db.execute('SELECT snapshot_date, total_value, invested_value FROM portfolio_history').fetchall()
    assert [tuple(row) for row in rows] == [(datetime.now().strftime('%Y-%m-%d'), 1200, 1000)]


def test_overview_totals_count_a_linked_cash_account_once(client, db, user_id):
    cash_id = make_account(db, user_id, 'Bank 3%')
    add_tx(db, user_id, cash_id, 'income', 1000, ft.shift_month(CURRENT, -1))
    account_id = make_investment_account(db, user_id)
    etf_id = make_holding(db, user_id, account_id, 'ETF', 10, 100, 110, name='World ETF')
    linked_id = make_holding(db, user_id, account_id, 'Cash', 0, 0, 0, name='Bank 3% holding')
    db.execute('UPDATE investment_holdings SET linked_account_id = ? WHERE id = ?', (cash_id, linked_id))
    db.commit()

    data = ft.build_investment_dashboard_data(db, user_id, 'EUR')
    assert data['total_portfolio_value'] == 2100
    assert data['total_return'] == pytest.approx(100)
    assert data['total_return_pct'] == pytest.approx(100 / 2000 * 100)
    weights = {item['id']: item['weight_pct'] for item in data['holdings']}
    assert weights[etf_id] == pytest.approx(1100 / 2100 * 100)
    assert data['holdings'][0]['id'] == etf_id  # largest first

    page = client.get('/dashboard').get_data(as_text=True)
    # Cash 1,000 + portfolio 2,100, of which 1,000 is that same cash account.
    assert 'Net worth</div>\n                    <div class="stat-value stat-value-lg">€2,100.00</div>' in page
    assert 'World ETF' in page


def test_liquidity_is_the_cash_accounts_in_euros_by_currency(client, db, user_id):
    eur_id = make_account(db, user_id, 'Main')
    usd_id = make_account(db, user_id, 'Dollars', currency='USD')
    add_tx(db, user_id, eur_id, 'income', 500, CURRENT)
    add_tx(db, user_id, usd_id, 'income', 100, CURRENT)
    make_investment_account(db, user_id)  # a portfolio is not liquidity

    page = client.get('/dashboard').get_data(as_text=True)
    # 500 EUR + 100 USD at the test rate of 0.9.
    assert 'stat-value stat-value-lg text-success">€590.00</div>' in page
    assert '€500.00 &middot;' in page and '$100.00 (&asymp; €90.00)' in page
