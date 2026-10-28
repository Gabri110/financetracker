"""Exchange rates: persisted once a day, cross rates, and visible gaps."""
import pytest

import app as ft
from tests.conftest import fake_fetch_rates
from tests.helpers import make_account


def test_daily_rates_are_saved_and_fetched_once(client, db, monkeypatch):
    calls = []

    def counting_fetch(base_currency):
        calls.append(base_currency)
        return fake_fetch_rates(base_currency)

    monkeypatch.setattr(ft, 'fetch_ecb_rates_for_base', counting_fetch)
    client.get('/dashboard')
    client.get('/reports')

    assert calls == ['EUR']
    saved = db.execute(
        "SELECT COUNT(*) FROM exchange_rates WHERE to_currency = 'EUR' AND date(updated_at) = date('now')"
    ).fetchone()[0]
    assert saved == len(fake_fetch_rates('EUR'))


def test_cross_rate_goes_through_base_currency(app, db):
    db.executemany(
        'INSERT INTO exchange_rates (from_currency, to_currency, rate) VALUES (?, ?, ?)',
        [('USD', 'EUR', 0.9), ('GBP', 'EUR', 1.2)],
    )
    db.commit()
    assert ft.get_conversion_rate(db, 'GBP', 'USD') == pytest.approx(1.2 / 0.9)
    assert ft.get_conversion_rate(db, 'EUR', 'USD') == pytest.approx(1 / 0.9)


def test_missing_rate_is_flagged_not_silent(client, db, user_id):
    account_id = make_account(db, user_id, name='Krona', currency='SEK')
    db.execute(
        '''INSERT INTO transactions (user_id, account_id, transaction_type, amount, date)
           VALUES (?, ?, 'income', 100, '2026-01-01')''',
        (user_id, account_id),
    )
    db.commit()

    page = client.get('/dashboard').get_data(as_text=True)
    assert 'No exchange rate for' in page
    assert 'SEK' in page


def test_ecb_sync_keeps_a_manual_rate(app, db):
    db.execute("INSERT INTO exchange_rates (from_currency, to_currency, rate, provider) VALUES ('USD', 'EUR', 0.5, 'manual')")
    db.commit()
    with app.test_request_context():
        ft.sync_rates_for_base(ft.get_db(), 'EUR')
        ft.get_db().commit()
    rows = dict(db.execute("SELECT from_currency, rate FROM exchange_rates WHERE to_currency = 'EUR'").fetchall())
    assert rows['USD'] == 0.5
    assert rows['GBP'] == 1.2  # the others still come from the ECB


def test_a_manual_rate_entered_today_does_not_skip_the_ecb_sync(client, db, monkeypatch):
    calls = []
    monkeypatch.setattr(ft, 'fetch_ecb_rates_for_base', lambda base: calls.append(base) or fake_fetch_rates(base))
    client.post('/options/rates/update', data={'from_currency': 'USD', 'to_currency': 'EUR', 'rate': '0.5'})
    client.get('/dashboard')
    assert calls == ['EUR']


def usd_eur(db):
    return tuple(db.execute(
        "SELECT rate, provider FROM exchange_rates WHERE from_currency = 'USD' AND to_currency = 'EUR'"
    ).fetchone())


def test_saving_an_unchanged_rate_does_not_pin_it(client, db):
    client.get('/dashboard')  # ECB: 1 USD = 0.9 EUR
    client.post('/options/rates/update', data={'from_currency': 'USD', 'to_currency': 'EUR', 'rate': '0.900000'})
    assert usd_eur(db) == (0.9, 'ecb')


def test_use_ecb_drops_a_manual_rate(client, db):
    client.get('/dashboard')
    client.post('/options/rates/update', data={'from_currency': 'USD', 'to_currency': 'EUR', 'rate': '0.5'})
    assert usd_eur(db) == (0.5, 'manual')
    assert 'Use ECB' in client.get('/options').get_data(as_text=True)

    client.post('/options/rates/reset', data={'from_currency': 'USD', 'to_currency': 'EUR'})
    assert usd_eur(db) == (0.9, 'ecb')


def test_use_ecb_keeps_the_manual_rate_while_the_ecb_is_unreachable(client, db, monkeypatch):
    client.get('/dashboard')
    client.post('/options/rates/update', data={'from_currency': 'USD', 'to_currency': 'EUR', 'rate': '0.5'})

    def offline(base):
        raise OSError('network unreachable')

    monkeypatch.setattr(ft, 'fetch_ecb_rates_for_base', offline)
    page = client.post('/options/rates/reset', data={'from_currency': 'USD', 'to_currency': 'EUR'},
                       follow_redirects=True).get_data(as_text=True)
    assert 'keeps its manual rate' in page
    assert usd_eur(db) == (0.5, 'manual')


def test_sync_now_counts_only_the_rates_it_changed(client, db):
    client.get('/dashboard')
    client.post('/options/rates/update', data={'from_currency': 'USD', 'to_currency': 'EUR', 'rate': '0.5'})
    page = client.post('/options/sync-rates', follow_redirects=True).get_data(as_text=True)
    assert f'Synced {len(fake_fetch_rates("EUR")) - 1} ECB exchange rates' in page
    assert 'Kept 1 manual rate' in page


def test_a_quote_without_currency_is_not_converted(app):
    with app.test_request_context():
        assert ft.convert_quote_to_holding_currency(ft.get_db(), 100, None, 'USD', 'EUR') == 100
        assert ft.convert_quote_to_holding_currency(ft.get_db(), 100, '', 'GBP', 'EUR') == 100


def test_a_quote_without_a_rate_is_refused_not_taken_one_to_one(app):
    with app.test_request_context():
        with pytest.raises(ValueError, match='exchange rate'):
            ft.convert_quote_to_holding_currency(ft.get_db(), 100, 'JPY', 'EUR', 'EUR')


@pytest.mark.parametrize('rate', ['nan', 'inf', '1e999', '-1', '0'])
def test_manual_rate_rejects_non_finite_and_non_positive(client, db, rate):
    response = client.post('/options/rates/update', data={'from_currency': 'USD', 'to_currency': 'EUR', 'rate': rate})
    assert response.status_code == 302
    assert db.execute(
        "SELECT COUNT(*) FROM exchange_rates WHERE from_currency = 'USD' AND to_currency = 'EUR' AND provider = 'manual'"
    ).fetchone()[0] == 0
