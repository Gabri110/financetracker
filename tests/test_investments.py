"""Investment returns: no double counting, correct evolution baselines, trade prices."""
import json
from datetime import datetime
from decimal import Decimal

import pytest

import app as ft
from tests.helpers import add_operation, make_account, make_holding, make_investment_account, write_xlsx

YEAR = datetime.now().year


def dashboard_item(db, user_id, holding_id):
    data = ft.build_investment_dashboard_data(db, user_id, 'EUR')
    return next(item for item in data['holdings'] if item['id'] == holding_id)


def days(start, end):
    return (datetime.strptime(end, '%Y-%m-%d') - datetime.strptime(start, '%Y-%m-%d')).days


def valuation_returns(db, holding_id):
    return [
        row['return_amount'] for row in db.execute(
            'SELECT return_amount FROM investment_valuations WHERE holding_id = ? ORDER BY valuation_date, id',
            (holding_id,),
        )
    ]


def test_mintos_evolution_return_counted_once(client, db, user_id):
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'Mintos Lending', 1, 1000, 1000)
    add_operation(db, user_id, account_id, holding_id, 'deposit', 1000, f'{YEAR}-01-10')

    client.post('/investments/evolution/add', data={
        'holding_id': holding_id, 'valuation_date': f'{YEAR}-02-01', 'total_value': '1010',
    })

    item = dashboard_item(db, user_id, holding_id)
    assert item['total_return_abs_base'] == pytest.approx(10)
    assert item['ytd_return_base'] == pytest.approx(10)
    # No synthetic 'dividend' operation is written alongside the valuation.
    assert db.execute(
        "SELECT COUNT(*) FROM investment_operations WHERE operation_type = 'dividend'"
    ).fetchone()[0] == 0
    data = ft.build_investment_dashboard_data(db, user_id, 'EUR')
    assert data['dividend_ytd'] == 0


def test_evolution_baseline_includes_deposits_since_last_valuation(client, db, user_id):
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'Mintos Lending', 1, 1000, 1000)
    add_operation(db, user_id, account_id, holding_id, 'deposit', 1000, f'{YEAR}-01-10')
    client.post('/investments/evolution/add', data={
        'holding_id': holding_id, 'valuation_date': f'{YEAR}-01-31', 'total_value': '1000',
    })
    add_operation(db, user_id, account_id, holding_id, 'deposit', 500, f'{YEAR}-02-10')
    client.post('/investments/evolution/add', data={
        'holding_id': holding_id, 'valuation_date': f'{YEAR}-02-28', 'total_value': '1510',
    })

    # 1510 - (1000 + 500 deposited) = 10, not 510.
    assert valuation_returns(db, holding_id) == [pytest.approx(0), pytest.approx(10)]


def test_a_back_dated_evolution_keeps_the_newer_value(client, db, user_id):
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'Mintos Lending', 1, 1000, 1000)
    client.post('/investments/evolution/add', data={
        'holding_id': holding_id, 'valuation_date': f'{YEAR}-10-01', 'total_value': '1100',
    })
    client.post('/investments/evolution/add', data={  # back-fill an older month
        'holding_id': holding_id, 'valuation_date': f'{YEAR}-09-01', 'total_value': '1050',
    })
    price = db.execute('SELECT current_price FROM investment_holdings WHERE id = ?', (holding_id,)).fetchone()[0]
    assert price == pytest.approx(1100)
    assert db.execute('SELECT COUNT(*) FROM investment_valuations').fetchone()[0] == 2


def test_an_older_mintos_statement_does_not_add_its_deposits_to_a_newer_value(client, db, user_id):
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'Mintos Lending', 1, 1000, 1000)
    client.post('/investments/evolution/add', data={
        'holding_id': holding_id, 'valuation_date': f'{YEAR}-10-01', 'total_value': '1150',
    })
    holding = db.execute('SELECT * FROM investment_holdings WHERE id = ?', (holding_id,)).fetchone()
    with ft.app.test_request_context():
        connection = ft.get_db()
        ft.import_mintos_statement(connection, user_id, holding, {
            'flows': [{'id_transaction': 'mintos_d1', 'operation_type': 'deposit',
                       'amount': Decimal('100.00'), 'date': f'{YEAR}-08-15'}],
            'current_total_value': Decimal('1080.00'),
            'statement_end_date': f'{YEAR}-09-01',
        })
        connection.commit()
    row = db.execute('SELECT avg_cost, current_price FROM investment_holdings WHERE id = ?', (holding_id,)).fetchone()
    assert (row['avg_cost'], row['current_price']) == (pytest.approx(1100), pytest.approx(1150))


def test_dashboard_totals_ignore_accounts_kept_off_the_dashboard(app, db, user_id):
    shown = make_investment_account(db, user_id, name='Shown')
    hidden = make_investment_account(db, user_id, name='Hidden')
    db.execute('UPDATE accounts SET is_investment_dashboard = 0 WHERE id = ?', (hidden,))
    db.commit()
    for account_id, amount in ((shown, 10), (hidden, 1000)):
        holding_id = make_holding(db, user_id, account_id, 'ETF', 1, 100, 100)
        add_operation(db, user_id, account_id, holding_id, 'dividend', amount, f'{YEAR}-01-15')
        db.execute(
            '''INSERT INTO investment_operations (user_id, account_id, holding_id, operation_type, amount,
                                                  realized_gain, currency, operation_date)
               VALUES (?, ?, ?, 'sell', 0, ?, 'EUR', ?)''',
            (user_id, account_id, holding_id, amount, f'{YEAR}-01-20'),
        )
    db.commit()
    with app.test_request_context():
        data = ft.build_investment_dashboard_data(ft.get_db(), user_id, 'EUR')
    assert data['realized_gain'] == pytest.approx(10)
    assert data['dividend_ytd'] == pytest.approx(10)

    # An account turned into another type keeps its flag, but leaves the dashboard.
    db.execute("UPDATE accounts SET account_type = 'savings' WHERE id = ?", (shown,))
    db.commit()
    with app.test_request_context():
        data = ft.build_investment_dashboard_data(ft.get_db(), user_id, 'EUR')
    assert (data['realized_gain'], data['dividend_ytd']) == (0, 0)


def test_a_moved_holding_keeps_its_returns_in_the_dashboard_totals(app, db, user_id):
    old_broker = make_investment_account(db, user_id, name='Old broker')
    new_broker = make_investment_account(db, user_id, name='New broker')
    holding_id = make_holding(db, user_id, old_broker, 'ETF', 1, 100, 100)
    add_operation(db, user_id, old_broker, holding_id, 'dividend', 20, f'{YEAR}-01-15')
    db.execute('UPDATE investment_holdings SET account_id = ? WHERE id = ?', (new_broker, holding_id))
    db.execute("UPDATE accounts SET account_type = 'savings' WHERE id = ?", (old_broker,))
    db.commit()
    with app.test_request_context():
        data = ft.build_investment_dashboard_data(ft.get_db(), user_id, 'EUR')
    assert data['dividend_ytd'] == pytest.approx(20)


def test_deleting_the_old_account_keeps_a_moved_holdings_history(client, db, user_id):
    old_broker = make_investment_account(db, user_id, name='Old broker')
    new_broker = make_investment_account(db, user_id, name='New broker')
    holding_id = make_holding(db, user_id, old_broker, 'ETF', 1, 100, 100)
    add_operation(db, user_id, old_broker, holding_id, 'dividend', 20, f'{YEAR}-01-15')
    # Moved before the edit form carried operations along.
    db.execute('UPDATE investment_holdings SET account_id = ? WHERE id = ?', (new_broker, holding_id))
    db.commit()

    client.post(f'/accounts/{old_broker}/delete')

    assert [tuple(r) for r in db.execute('SELECT account_id, amount FROM investment_operations')] == [(new_broker, 20)]


def test_deleting_the_account_a_holding_moved_into_deletes_its_history(client, db, user_id):
    old_broker = make_investment_account(db, user_id, name='Old broker')
    new_broker = make_investment_account(db, user_id, name='New broker')
    holding_id = make_holding(db, user_id, old_broker, 'ETF', 1, 100, 100)
    add_operation(db, user_id, old_broker, holding_id, 'dividend', 20, f'{YEAR}-01-15')
    db.execute('UPDATE investment_holdings SET account_id = ? WHERE id = ?', (new_broker, holding_id))
    db.commit()

    client.post(f'/accounts/{new_broker}/delete')

    assert db.execute('SELECT COUNT(*) FROM investment_operations').fetchone()[0] == 0
    assert db.execute('SELECT COUNT(*) FROM investment_holdings').fetchone()[0] == 0


def test_a_back_dated_manual_mintos_deposit_is_not_added_to_a_newer_value(client, db, user_id):
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'Mintos Lending', 1, 1000, 1000)
    client.post('/investments/evolution/add', data={
        'holding_id': holding_id, 'valuation_date': f'{YEAR}-10-01', 'total_value': '1150',
    })
    for date in (f'{YEAR}-08-15', f'{YEAR}-10-05'):
        client.post('/investments/operations/add', data={
            'account_id': account_id, 'holding_id': holding_id, 'operation_type': 'deposit',
            'amount': '100', 'currency': 'EUR', 'operation_date': date,
        })
    row = db.execute('SELECT avg_cost, current_price FROM investment_holdings WHERE id = ?', (holding_id,)).fetchone()
    assert (row['avg_cost'], row['current_price']) == (pytest.approx(1200), pytest.approx(1250))


def test_a_back_dated_reinvest_keeps_a_newer_reinvest_price(client, db, user_id):
    client.get('/dashboard')
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'ETF', 10, 90, 90, currency='EUR')
    for date, price in ((f'{YEAR}-06-01', '110'), (f'{YEAR}-03-01', '95')):
        client.post('/investments/operations/add', data={
            'account_id': account_id, 'holding_id': holding_id, 'operation_type': 'dividend',
            'is_reinvested': 'on', 'quantity': '0', 'price_per_unit': price, 'amount': '10', 'currency': 'EUR',
            'operation_date': date,
        })
    price = db.execute('SELECT current_price FROM investment_holdings WHERE id = ?', (holding_id,)).fetchone()[0]
    assert price == pytest.approx(110)


def test_fixed_income_evolution_uses_current_position(client, db, user_id):
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'Fixed Income Fund', 20, 100, 100)

    client.post('/investments/evolution/add', data={
        'holding_id': holding_id, 'valuation_date': f'{YEAR}-03-01', 'return_pct': '1',
    })

    price = db.execute('SELECT current_price FROM investment_holdings WHERE id = ?', (holding_id,)).fetchone()[0]
    assert price == pytest.approx(101)
    item = dashboard_item(db, user_id, holding_id)
    # 20 units * +1 = 20, counted once (it already lives in the price).
    assert item['total_return_abs_base'] == pytest.approx(20)


def test_ytd_uses_last_valuation_before_this_year(client, db, user_id):
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'Mintos Lending', 1, 1000, 1100)
    db.execute(
        '''INSERT INTO investment_valuations (user_id, holding_id, valuation_date, total_value, currency, return_amount)
           VALUES (?, ?, ?, 1050, 'EUR', 50)''',
        (user_id, holding_id, f'{YEAR - 1}-12-31'),
    )
    db.commit()
    add_operation(db, user_id, account_id, holding_id, 'deposit', 30, f'{YEAR}-03-01')

    item = dashboard_item(db, user_id, holding_id)
    # 1100 now - (1050 at year start + 30 deposited this year) = 20
    assert item['ytd_return_base'] == pytest.approx(20)


def test_migration_drops_only_synthetic_dividends(app, db, user_id):
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'ETF', 1, 100, 100)
    add_operation(db, user_id, account_id, holding_id, 'dividend', 5, f'{YEAR}-01-01',
                  note='Auto return from valuation. imported')
    add_operation(db, user_id, account_id, holding_id, 'dividend', 7, f'{YEAR}-01-02', note='Real payout')
    db.execute('PRAGMA user_version = 2')
    db.commit()

    ft.run_migrations(db)

    notes = [row[0] for row in db.execute("SELECT note FROM investment_operations WHERE operation_type = 'dividend'")]
    assert notes == ['Real payout']
    assert db.execute('PRAGMA user_version').fetchone()[0] == len(ft.MIGRATIONS)


def test_back_dated_buy_keeps_newer_price(client, db, user_id):
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'ETF', 1, 100, 100)
    add_operation(db, user_id, account_id, holding_id, 'buy', 100, f'{YEAR}-05-01')
    db.execute('UPDATE investment_holdings SET current_price = 150 WHERE id = ?', (holding_id,))
    db.commit()

    client.post('/investments/operations/add', data={
        'account_id': account_id, 'holding_id': holding_id, 'operation_type': 'buy',
        'quantity': '1', 'price_per_unit': '90', 'amount': '90', 'currency': 'EUR',
        'operation_date': f'{YEAR}-01-15',
    })

    row = db.execute('SELECT quantity, avg_cost, current_price FROM investment_holdings WHERE id = ?',
                     (holding_id,)).fetchone()
    assert row['quantity'] == pytest.approx(2)
    assert row['avg_cost'] == pytest.approx(95)
    assert row['current_price'] == pytest.approx(150)


def test_sell_in_other_currency_realizes_gain_in_trade_currency(client, db, user_id):
    client.get('/dashboard')  # loads the (fake) ECB rates: 1 USD = 0.9 EUR
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'ETF', 10, 90, 90, currency='EUR')

    client.post('/investments/operations/add', data={
        'account_id': account_id, 'holding_id': holding_id, 'operation_type': 'sell',
        'quantity': '1', 'price_per_unit': '110', 'amount': '110', 'currency': 'USD',
        'operation_date': f'{YEAR}-06-01',
    })

    # Cost 90 EUR = 100 USD, sold at 110 USD -> +10 USD realized.
    gain, currency = db.execute(
        "SELECT realized_gain, currency FROM investment_operations WHERE operation_type = 'sell'"
    ).fetchone()
    assert (gain, currency) == (pytest.approx(10), 'USD')


def test_mintos_latest_statement_is_chosen_by_date_not_name(app, db, user_id, tmp_path):
    folder = tmp_path / 'raw' / 'mintos'
    header = ['Date', 'Transaction Type', 'Amount', 'Currency', 'Date from']
    write_xlsx(folder / 'Mintos 22_06_2026.xlsx', [
        header,
        [datetime(2026, 1, 5), 'Deposits', 100, 'EUR', datetime(2026, 1, 1)],
        [datetime(2026, 6, 20), 'Interest received', 1, 'EUR', None],
    ])
    write_xlsx(folder / 'Mintos 05_08_2026.xlsx', [
        header,
        [datetime(2026, 1, 5), 'Deposits', 100, 'EUR', datetime(2026, 1, 1)],
        [datetime(2026, 8, 1), 'Interest received', 3, 'EUR', None],
    ])
    account_id = make_investment_account(db, user_id)

    plan = ft.build_mintos_import_plan(db, user_id, account_id, None, True)

    assert plan['statement_end_date'] == '2026-08-01'
    assert plan['current_total_value'] == Decimal('103.00')


def test_mintos_withdrawals_and_bonuses_move_cost_and_value(client, db, user_id, tmp_path):
    write_xlsx(tmp_path / 'raw' / 'mintos' / 'Mintos 03_11_2026.xlsx', [
        ['Date', 'Transaction Type', 'Amount', 'Currency'],
        [datetime(2026, 5, 11), 'Deposits', 1000, 'EUR'],
        [datetime(2026, 5, 16), 'Investment', -800, 'EUR'],
        [datetime(2026, 8, 14), 'Bonus', 25, 'EUR'],
        [datetime(2026, 9, 1), 'Interest received', 10, 'EUR'],
        [datetime(2026, 10, 12), 'Withdrawal', -100, 'EUR'],
    ])
    account_id = make_investment_account(db, user_id)

    preview = client.post('/import/mintos/preview', data={'account_id': account_id, 'create_holding': 'on'})
    assert b'Withdrawals (cost basis)' in preview.data
    assert b'rows skipped' not in preview.data
    for _ in range(2):  # importing the same statement again changes nothing
        client.post('/import/mintos/confirm', data={
            'settings_json': json.dumps({'account_id': account_id, 'create_holding': True}),
        })

    holding = db.execute('SELECT id, avg_cost, current_price FROM investment_holdings').fetchone()
    # 900 still in, worth that plus the bonus and the interest.
    assert (holding['avg_cost'], holding['current_price']) == (pytest.approx(900), pytest.approx(935))
    assert [tuple(row) for row in db.execute(
        'SELECT operation_type, amount, operation_date FROM investment_operations ORDER BY operation_date'
    )] == [('deposit', 1000, '2026-05-11'), ('withdrawal', 100, '2026-10-12')]
    assert valuation_returns(db, holding['id']) == [pytest.approx(35)]


def test_a_trade_without_a_rate_is_refused(client, db, user_id):
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'ETF', 10, 90, 90, currency='EUR')
    client.post('/investments/operations/add', data={
        'account_id': account_id, 'holding_id': holding_id, 'operation_type': 'buy',
        'quantity': '1', 'price_per_unit': '15000', 'amount': '15000', 'currency': 'JPY',
        'operation_date': f'{YEAR}-06-01',
    })
    row = db.execute('SELECT quantity, avg_cost FROM investment_holdings WHERE id = ?', (holding_id,)).fetchone()
    assert (row['quantity'], row['avg_cost']) == (10, 90)
    assert db.execute('SELECT COUNT(*) FROM investment_operations').fetchone()[0] == 0


def test_a_reinvested_dividend_is_converted_to_the_holding_currency(client, db, user_id):
    client.get('/dashboard')  # loads the (fake) ECB rates: 1 USD = 0.9 EUR
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'ETF', 10, 90, 90, currency='EUR')
    client.post('/investments/operations/add', data={
        'account_id': account_id, 'holding_id': holding_id, 'operation_type': 'dividend',
        'is_reinvested': 'on', 'quantity': '0', 'price_per_unit': '100', 'amount': '100', 'currency': 'USD',
        'operation_date': f'{YEAR}-06-01',
    })
    row = db.execute('SELECT quantity, avg_cost, current_price FROM investment_holdings WHERE id = ?',
                     (holding_id,)).fetchone()
    assert row['quantity'] == pytest.approx(11)
    assert row['avg_cost'] == pytest.approx((10 * 90 + 90) / 11, abs=0.01)  # 100 USD = 90 EUR
    assert row['current_price'] == pytest.approx(90)


@pytest.mark.parametrize('value', ['nan', 'inf', '1e999'])
def test_snapshot_rejects_non_finite_values(client, db, user_id, value):
    response = client.post('/investments/snapshots/add', data={
        'snapshot_date': '2026-01-31', 'currency': 'EUR', 'total_value': value,
    })
    assert response.status_code == 302
    assert db.execute('SELECT COUNT(*) FROM investment_snapshots').fetchone()[0] == 0


@pytest.mark.parametrize('asset_class', ['Private Equity Fund', 'ETF'])
def test_editing_a_holding_keeps_the_isin_the_form_hides(client, db, user_id, asset_class):
    # The form disables (so doesn't send) the ISIN field unless the class is IF.
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, asset_class, 20, 100, 105)
    db.execute("UPDATE investment_holdings SET isin = 'LU0000000PE1' WHERE id = ?", (holding_id,))
    db.commit()
    client.post(f'/investments/holdings/{holding_id}/edit', data={
        'account_id': account_id, 'asset_name': 'Asset', 'ticker': '', 'asset_class': asset_class,
        'currency': 'EUR', 'quantity': '21', 'avg_cost': '101', 'current_price': '105',
    })
    row = db.execute('SELECT isin, quantity, avg_cost FROM investment_holdings WHERE id = ?', (holding_id,)).fetchone()
    assert (row['isin'], row['quantity'], row['avg_cost']) == ('LU0000000PE1', 21, 101)


def test_editing_an_if_holding_keeps_the_ticker_the_form_hides(client, db, user_id):
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'IF', 10, 10, 10)
    db.execute("UPDATE investment_holdings SET ticker = 'FUND', isin = 'IE0000000IF1' WHERE id = ?", (holding_id,))
    db.commit()
    client.post(f'/investments/holdings/{holding_id}/edit', data={
        'account_id': account_id, 'asset_name': 'Asset', 'isin': 'IE0000000IF2', 'asset_class': 'IF',
        'currency': 'EUR', 'quantity': '10', 'avg_cost': '10', 'current_price': '10',
    })
    row = db.execute('SELECT ticker, isin FROM investment_holdings WHERE id = ?', (holding_id,)).fetchone()
    assert (row['ticker'], row['isin']) == ('FUND', 'IE0000000IF2')


def test_money_market_fund_return_counts_withdrawals_and_shows_a_percentage(client, db, user_id):
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'Money Market Fund', 1, 0, 0, name='Fund EUR')
    for operation_type, amount, day in (('deposit', '1000', '01-10'), ('withdrawal', '400', '03-01')):
        client.post('/investments/operations/add', data={
            'account_id': account_id, 'holding_id': holding_id, 'operation_type': operation_type,
            'quantity': '0', 'price_per_unit': '0', 'amount': amount, 'currency': 'EUR',
            'operation_date': f'{YEAR}-{day}',
        })
    row = db.execute('SELECT quantity, avg_cost, current_price FROM investment_holdings WHERE id = ?',
                     (holding_id,)).fetchone()
    assert (row['quantity'], row['avg_cost'], row['current_price']) == (1, 600, 600)

    client.post('/investments/evolution/add', data={
        'holding_id': holding_id, 'valuation_date': f'{YEAR}-04-01', 'total_value': '612',
    })
    item = dashboard_item(db, user_id, holding_id)
    assert item['total_return_abs_base'] == pytest.approx(12)
    # The % is on the money it had on average (1000, less the 400 for the month after
    # March 1st), not on the 600 left: 12 / 600 would overstate it.
    capital = 1000 - 400 * days(f'{YEAR}-03-01', f'{YEAR}-04-01') / days(f'{YEAR}-01-10', f'{YEAR}-04-01')
    assert item['total_return_pct'] == pytest.approx(12 / capital * 100)
    assert item['ytd_return_pct'] == pytest.approx(item['total_return_pct'])
    assert valuation_returns(db, holding_id) == [12]


def test_money_market_fund_ytd_percentage_starts_from_the_value_at_new_year(client, db, user_id):
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'Money Market Fund', 1, 0, 0, name='Fund EUR')
    for operation_type, amount, day in (('deposit', '1000', f'{YEAR - 1}-07-01'),
                                        ('withdrawal', '500', f'{YEAR}-01-31')):
        if operation_type == 'withdrawal':
            client.post('/investments/evolution/add', data={
                'holding_id': holding_id, 'valuation_date': f'{YEAR - 1}-12-31', 'total_value': '1050',
            })
        client.post('/investments/operations/add', data={
            'account_id': account_id, 'holding_id': holding_id, 'operation_type': operation_type,
            'quantity': '0', 'price_per_unit': '0', 'amount': amount, 'currency': 'EUR', 'operation_date': day,
        })
    client.post('/investments/evolution/add', data={
        'holding_id': holding_id, 'valuation_date': f'{YEAR}-03-01', 'total_value': '560',
    })

    item = dashboard_item(db, user_id, holding_id)
    assert (item['total_return_abs_base'], item['ytd_return_base']) == (60, 10)
    withdrawn_share = days(f'{YEAR}-01-31', f'{YEAR}-03-01')
    all_time = 1000 - 500 * withdrawn_share / days(f'{YEAR - 1}-07-01', f'{YEAR}-03-01')
    this_year = 1050 - 500 * withdrawn_share / days(f'{YEAR}-01-01', f'{YEAR}-03-01')
    assert item['total_return_pct'] == pytest.approx(60 / all_time * 100)
    assert item['ytd_return_pct'] == pytest.approx(10 / this_year * 100)


def test_a_hand_valued_money_market_fund_keeps_its_plain_percentage(db, user_id):
    account_id = make_investment_account(db, user_id)
    holding_id = make_holding(db, user_id, account_id, 'Money Market Fund', 1, 100, 103, name='Fund USD')
    assert dashboard_item(db, user_id, holding_id)['total_return_pct'] == pytest.approx(3)


def test_a_holding_linked_to_a_cash_account_earns_its_interest(client, db, user_id):
    # A 3% current account: value = its balance, return = the interest booked there.
    account_id = make_investment_account(db, user_id)
    cash_id = make_account(db, user_id, 'Bank 3%')
    interest_id = db.execute(
        "INSERT INTO categories (user_id, name, category_type) VALUES (?, 'Intereses', 'income')", (user_id,),
    ).lastrowid
    for amount, category, day in ((1000, None, f'{YEAR - 1}-12-01'), (5, interest_id, f'{YEAR - 1}-12-31'),
                                  (2.5, interest_id, f'{YEAR}-01-31')):
        db.execute(
            '''INSERT INTO transactions (user_id, account_id, category_id, transaction_type, amount, date)
               VALUES (?, ?, ?, 'income', ?, ?)''',
            (user_id, cash_id, category, amount, day),
        )
    db.commit()
    client.post('/investments/holdings/add', data={
        'account_id': account_id, 'asset_name': 'Bank 3%', 'asset_class': 'Cash', 'ticker': '',
        'quantity': '0', 'avg_cost': '0', 'current_price': '0', 'currency': 'EUR',
        'linked_account_id': cash_id, 'linked_category_id': interest_id,
    })
    holding_id = db.execute("SELECT id FROM investment_holdings WHERE asset_name = 'Bank 3%'").fetchone()[0]

    item = dashboard_item(db, user_id, holding_id)
    assert (item['current_value_base'], item['invested_value_base']) == (1007.5, 1000)
    assert item['total_return_abs_base'] == pytest.approx(7.5)
    assert item['ytd_return_base'] == pytest.approx(2.5)
    # The % is on the account's average balance since its first transaction.
    today = datetime.now().strftime('%Y-%m-%d')
    period, this_year = days(f'{YEAR - 1}-12-01', today), days(f'{YEAR}-01-01', today)
    average = 1000 + 5 * days(f'{YEAR - 1}-12-31', today) / period + 2.5 * days(f'{YEAR}-01-31', today) / period
    average_this_year = 1005 + 2.5 * days(f'{YEAR}-01-31', today) / this_year
    assert item['total_return_pct'] == pytest.approx(7.5 / average * 100, abs=1e-5)
    assert item['ytd_return_pct'] == pytest.approx(2.5 / average_this_year * 100, abs=1e-5)


def test_holding_link_ignores_accounts_and_categories_that_dont_fit(client, db, user_id):
    account_id = make_investment_account(db, user_id)
    expense_id = db.execute(
        "INSERT INTO categories (user_id, name, category_type) VALUES (?, 'Food', 'expense')", (user_id,),
    ).lastrowid
    db.commit()
    client.post('/investments/holdings/add', data={
        'account_id': account_id, 'asset_name': 'Odd link', 'asset_class': 'Cash', 'ticker': '',
        'quantity': '0', 'avg_cost': '0', 'current_price': '0', 'currency': 'EUR',
        'linked_account_id': account_id, 'linked_category_id': expense_id,  # an investment account, an expense
    })
    row = db.execute("SELECT linked_account_id, linked_category_id FROM investment_holdings WHERE asset_name = 'Odd link'"
                     ).fetchone()
    assert (row['linked_account_id'], row['linked_category_id']) == (None, None)
