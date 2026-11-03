"""Overview and Income & Spending figures: monthly averages, savings, categories, and the
investment summary with its daily history."""
from datetime import datetime

import pytest

import app as ft
from tests.helpers import add_operation, make_account, make_holding, make_investment_account

YEAR = datetime.now().year
CURRENT = datetime.now().strftime('%Y-%m')
LAST_MONTH = ft.shift_month(CURRENT, -1)


def add_tx(db, user_id, account_id, transaction_type, amount, month, category_id=None):
    db.execute(
        '''INSERT INTO transactions (user_id, account_id, category_id, transaction_type, amount, date)
           VALUES (?, ?, ?, ?, ?, ?)''',
        (user_id, account_id, category_id, transaction_type, amount, f'{month}-15'),
    )
    db.commit()


def add_category(db, user_id, name, category_type, expense_group=None):
    category_id = db.execute(
        'INSERT INTO categories (user_id, name, category_type, expense_group) VALUES (?, ?, ?, ?)',
        (user_id, name, category_type, expense_group),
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


def test_overview_lists_every_spending_category(client, db, user_id):
    account_id = make_account(db, user_id)
    month = ft.shift_month(CURRENT, -1)
    for n in range(1, 11):
        add_tx(db, user_id, account_id, 'expense', n * 10, month, add_category(db, user_id, f'Spend {n}', 'expense'))
    # Refunded more than spent: listed with its negative total, not hidden in a sum.
    add_tx(db, user_id, account_id, 'income', 30, month, add_category(db, user_id, 'Refunded', 'expense'))

    page = client.get('/dashboard').get_data(as_text=True)
    assert all(f'Spend {n}</span>' in page for n in range(1, 11))
    assert 'Refunded</span>' in page and '€-30.00' in page
    assert 'Other</span>' not in page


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


def test_last_3_months_average_beside_the_year(client, db, user_id):
    account_id = make_account(db, user_id)
    add_tx(db, user_id, account_id, 'expense', 1200, ft.shift_month(CURRENT, -6))
    add_tx(db, user_id, account_id, 'expense', 900, ft.shift_month(CURRENT, -2))
    add_tx(db, user_id, account_id, 'expense', 5000, CURRENT)  # in progress: left out

    period = ft.cash_flow_period(db, user_id, '3m', CURRENT)
    assert period['key'] == '3m' and period['label'] == 'Last 3 months'
    assert period['months'] == ft.month_span(ft.shift_month(CURRENT, -3), ft.shift_month(CURRENT, -1))

    page = client.get('/dashboard').get_data(as_text=True)
    # The year averages 2,100 over 6 months; the last 3 months 900 over 3.
    assert '€350.00</div>' in page
    assert 'Last 3 months: <strong class="text-body">€300.00</strong> / month' in page

    page = client.get('/reports?period=3m').get_data(as_text=True)
    assert 'active" href="/reports?period=3m"' in page
    assert '€300.00 / month' in page


def test_money_market_funds_are_liquidity_counted_once(client, db, user_id):
    cash_id = make_account(db, user_id, 'Main')
    add_tx(db, user_id, cash_id, 'income', 500, CURRENT)
    account_id = make_investment_account(db, user_id)
    make_holding(db, user_id, account_id, 'ETF', 10, 100, 110, name='World ETF')
    make_holding(db, user_id, account_id, 'Money Market Fund', 1, 180, 200, name='Fund EUR')
    make_holding(db, user_id, account_id, 'Money Market Fund', 1, 100, 100, currency='USD', name='Fund USD')

    page = client.get('/dashboard').get_data(as_text=True)
    # Liquidity: 500 cash + 200 EUR fund + 100 USD fund at the test rate of 0.9.
    assert 'stat-value stat-value-lg text-success">€790.00</div>' in page
    assert '€700.00 &middot;' in page and '$100.00 (&asymp; €90.00)' in page
    # Still investments: 1,100 ETF + 290 in funds.
    assert 'stat-value stat-value-lg text-primary">€1,390.00</div>' in page
    # Net worth counts the funds once: 790 + 1,390 - 290.
    assert 'Net worth</div>\n                    <div class="stat-value stat-value-lg">€1,890.00</div>' in page
    assert 'Fund USD <span class="badge text-bg-light">Money Market Fund</span>' in page


def last_month_split(db, user_id):
    summary = ft.cash_flow_summary(ft.monthly_cash_flow(db, user_id, 'EUR', [LAST_MONTH]))
    return summary, ft.income_split(summary, ft.category_totals(db, user_id, 'EUR', [LAST_MONTH]))


def test_income_splits_into_spending_groups_and_what_is_saved(client, db, user_id):
    account_id = make_account(db, user_id)
    add_tx(db, user_id, account_id, 'income', 3000, LAST_MONTH, add_category(db, user_id, 'Pay', 'income'))
    add_tx(db, user_id, account_id, 'expense', 900, LAST_MONTH, add_category(db, user_id, 'Rent', 'expense', 'fixed'))
    food = add_category(db, user_id, 'Food', 'expense', 'optimizable')
    add_tx(db, user_id, account_id, 'expense', 400, LAST_MONTH, food)
    add_tx(db, user_id, account_id, 'income', 50, LAST_MONTH, food)  # a refund lowers its group
    add_tx(db, user_id, account_id, 'expense', 150, LAST_MONTH, add_category(db, user_id, 'Bars', 'expense', 'discretionary'))
    add_tx(db, user_id, account_id, 'expense', 600, LAST_MONTH, add_category(db, user_id, 'Car', 'expense', 'extraordinary'))
    add_tx(db, user_id, account_id, 'expense', 100, LAST_MONTH, add_category(db, user_id, 'Misc', 'expense'))
    add_tx(db, user_id, account_id, 'expense', 50, LAST_MONTH)  # uncategorized

    _, split = last_month_split(db, user_id)
    assert [(part['key'], part['total']) for part in split] == [
        ('fixed', 900), ('optimizable', 350), ('discretionary', 150), ('extraordinary', 600),
        ('unclassified', 150), ('saved', 850),
    ]
    assert [round(part['income_pct'], 2) for part in split] == [30, 11.67, 5, 20, 5, 28.33]
    assert sum(part['bar_pct'] for part in split) == pytest.approx(100)
    assert [category['name'] for category in split[4]['categories']] == ['Misc', 'Uncategorized']

    page = client.get('/dashboard').get_data(as_text=True)
    assert 'Where income goes' in page
    assert '>Fixed\n' in page and '<td class="text-end">30%</td>' in page and '<td class="text-end">28%</td>' in page
    assert 'Misc, Uncategorized' in page
    page = client.get('/reports').get_data(as_text=True)
    assert '<td class="text-end">11.7%</td>' in page and '<td class="text-end">28.3%</td>' in page


def test_spending_more_than_income_fills_the_split_bar(client, db, user_id):
    account_id = make_account(db, user_id)
    add_tx(db, user_id, account_id, 'income', 1000, LAST_MONTH)
    add_tx(db, user_id, account_id, 'expense', 1500, LAST_MONTH, add_category(db, user_id, 'Rent', 'expense', 'fixed'))

    _, split = last_month_split(db, user_id)
    fixed, saved = split[0], split[-1]
    assert (fixed['bar_pct'], fixed['income_pct']) == (100, 150)
    assert (saved['total'], saved['income_pct'], saved['bar_pct']) == (-500, -50, 0)
    # Groups with nothing in them still show; spending in no group only when there is some.
    assert [part['key'] for part in split] == ['fixed', 'optimizable', 'discretionary', 'extraordinary', 'saved']


def test_savings_go_to_investments_by_asset_class_and_the_rest_stays_cash(client, db, user_id):
    account_id = make_account(db, user_id)
    add_tx(db, user_id, account_id, 'income', 3000, LAST_MONTH)
    add_tx(db, user_id, account_id, 'expense', 1000, LAST_MONTH)
    broker = make_investment_account(db, user_id)
    world = make_holding(db, user_id, broker, 'ETF', 6, 100, 100, name='World ETF')
    emerging = make_holding(db, user_id, broker, 'ETF', 1, 100, 100, name='EM ETF')
    fund = make_holding(db, user_id, broker, 'Money Market Fund', 1, 400, 400, name='Fund')
    us_fund = make_holding(db, user_id, broker, 'IF', 1, 100, 100, currency='USD', name='US Fund')
    day = f'{LAST_MONTH}-20'
    add_operation(db, user_id, broker, world, 'buy', 600, day)
    add_operation(db, user_id, broker, emerging, 'buy', 200, day)
    add_operation(db, user_id, broker, emerging, 'sell', 100, day)
    add_operation(db, user_id, broker, fund, 'deposit', 500, day)
    add_operation(db, user_id, broker, fund, 'withdrawal', 100, day)
    add_operation(db, user_id, broker, us_fund, 'buy', 100, day, currency='USD')
    add_operation(db, user_id, broker, world, 'dividend', 30, day)  # a return, not money put in
    add_operation(db, user_id, broker, world, 'buy', 999, f'{CURRENT}-01')  # month in progress

    page = client.get('/dashboard').get_data(as_text=True)  # also syncs the (test) exchange rates
    assert 'Where savings go' in page
    assert 'Money Market Fund <span class="badge text-bg-light">liquid</span>' in page
    assert '&middot; 35%</span>' in page and 'World ETF, EM ETF' in page

    destinations = ft.savings_destinations(db, user_id, 'EUR', [LAST_MONTH], 2000)
    assert [(d['name'], d['total'], d['savings_pct'], d['liquid'], d['holdings']) for d in destinations] == [
        ('Kept as cash', 810, 40.5, False, []),
        ('ETF', 700, 35, False, ['World ETF', 'EM ETF']),
        ('Money Market Fund', 400, 20, True, ['Fund']),
        ('IF', 90, 4.5, False, ['US Fund']),  # 100 USD at the test rate of 0.9
    ]


def test_savings_have_no_shares_when_nothing_was_saved(client, db, user_id):
    account_id = make_account(db, user_id)
    add_tx(db, user_id, account_id, 'income', 1000, LAST_MONTH)
    add_tx(db, user_id, account_id, 'expense', 1200, LAST_MONTH)
    broker = make_investment_account(db, user_id)
    etf = make_holding(db, user_id, broker, 'ETF', 3, 100, 100, name='World ETF')
    add_operation(db, user_id, broker, etf, 'buy', 300, f'{LAST_MONTH}-20')

    destinations = ft.savings_destinations(db, user_id, 'EUR', [LAST_MONTH], -200)
    assert [(d['name'], d['total'], d['savings_pct']) for d in destinations] == [
        ('ETF', 300, None), ('Kept as cash', -500, None),
    ]
    page = client.get('/dashboard').get_data(as_text=True)
    assert 'Nothing was saved in this period' in page and 'Negative: money taken out' in page


def test_liquidity_in_months_of_spending_and_income(client, db, user_id):
    account_id = make_account(db, user_id)
    add_tx(db, user_id, account_id, 'income', 2000, LAST_MONTH)
    add_tx(db, user_id, account_id, 'expense', 600, LAST_MONTH, add_category(db, user_id, 'Rent', 'expense', 'fixed'))
    add_tx(db, user_id, account_id, 'expense', 300, LAST_MONTH, add_category(db, user_id, 'Food', 'expense', 'optimizable'))
    add_tx(db, user_id, account_id, 'expense', 100, LAST_MONTH, add_category(db, user_id, 'Bars', 'expense', 'discretionary'))
    # A one-off doesn't make the money run out faster every month.
    add_tx(db, user_id, account_id, 'expense', 1000, LAST_MONTH, add_category(db, user_id, 'Car', 'expense', 'extraordinary'))
    add_tx(db, user_id, account_id, 'income', 6000, CURRENT)  # liquidity: 6,000

    summary, split = last_month_split(db, user_id)
    months = ft.liquidity_in_months(6000, summary, split)
    assert (months['usual'], round(months['essential'], 2), months['income']) == (6, 6.67, 3)
    empty = ft.cash_flow_summary([])
    assert ft.liquidity_in_months(6000, empty, ft.income_split(empty, [])) == {
        'usual': None, 'essential': None, 'income': None,
    }

    page = client.get('/dashboard').get_data(as_text=True)
    assert '<div class="fs-4 fw-bold lh-1">6.0</div>\n                    <small class="text-muted text-nowrap"><i class="bi bi-hourglass-split"></i> months of spending' in page
    assert '<strong class="text-body">6.7</strong> of essentials' in page
    assert '<div class="fs-4 fw-bold lh-1">3.0</div>\n                    <small class="text-muted text-nowrap"><i class="bi bi-cash-coin"></i> months of income' in page
