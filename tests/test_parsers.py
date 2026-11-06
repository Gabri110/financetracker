"""Bank-export parsers and the shared amount/date/delimiter helpers.

All inputs are synthetic: never point these tests at files under data/raw.
"""
from datetime import datetime
from decimal import Decimal

import pytest

import app as ft
from tests.helpers import csv_text, write_xlsx


# --- shared helpers ---------------------------------------------------------

@pytest.mark.parametrize('raw, expected', [
    ('1.234,56', 1234.56),
    ('1,234.56', 1234.56),
    ('12,50', 12.5),
    ('-3.5', -3.5),
    ('12,5', 12.5),
    ('0,5', 0.5),
    ('1.234', 1234.0),
    ('1,234', 1234.0),
    ('1.234.567', 1234567.0),
    ('0.125', 0.125),
    ('1234.567', 1234.567),
    ('"  42 "', 42.0),
])
def test_parse_amount_string(raw, expected):
    assert ft.parse_amount_string(raw) == pytest.approx(expected)


def test_parse_amount_string_rejects_empty():
    with pytest.raises(ValueError):
        ft.parse_amount_string('')


@pytest.mark.parametrize('raw, expected', [
    ('2026-01-31', '2026-01-31'),
    ('31/01/2026', '2026-01-31'),
    ('01/31/2026', '2026-01-31'),
    ('31-01-2026', '2026-01-31'),
])
def test_parse_import_date(raw, expected):
    assert ft.parse_import_date(raw) == expected


def test_detect_delimiter_uses_header_line_only():
    # A ';' inside a description must not flip a comma file to ';'.
    sample = 'DATE,AMOUNT,DESCRIPTION\n2026-01-01,1.00,"rent; january"\n'
    assert ft.detect_delimiter(sample) == ','
    assert ft.detect_delimiter('DATE;AMOUNT\n2026-01-01;1,00\n') == ';'
    assert ft.detect_delimiter('DATE\tAMOUNT\n') == '\t'


# --- Revolut ------------------------------------------------------------------

REVOLUT_HEADERS = ['id', 'legId', 'type', 'state', 'startedDate', 'completedDate', 'createdDate',
                   'description', 'amount', 'amountWithCharges', 'currency', 'category',
                   'merchant_name', 'comment', 'reason']


def test_parse_revolut_csv():
    text = csv_text(REVOLUT_HEADERS, [
        ['r1', 'l1', 'CARD_PAYMENT', 'COMPLETED', '', '2026-03-02T10:00:00', '', 'Coffee', '-350', '-350',
         'EUR', 'restaurants', 'Cafe', '', ''],
        ['r2', 'l2a', 'EXCHANGE', 'COMPLETED', '', '2026-03-03T10:00:00', '', 'To USD', '-1000', '', 'EUR', '', '', '', ''],
        ['r2', 'l2b', 'EXCHANGE', 'COMPLETED', '', '2026-03-03T10:00:00', '', 'From EUR', '1080', '', 'USD', '', '', '', ''],
        ['r3', 'l3', 'TOPUP', 'PENDING', '', '', '2026-03-04T10:00:00', 'Top up', '5000', '', 'EUR', '', '', '', ''],
        ['r4', 'l4', 'CARD_PAYMENT', 'COMPLETED', '', '2026-03-05T10:00:00', '', 'Shop', '-1234', '-1250',
         'EUR', 'shopping', 'Shop', 'gift', ''],
    ])
    result = ft.parse_revolut_csv(text)
    rows = {row['id_transaction']: row for row in result['rows']}

    assert result['skipped'] == {'PENDING': 1}
    assert rows['rev_l1']['amount'] == Decimal('-3.50')
    assert rows['rev_l1']['transaction_type'] == 'expense'
    assert rows['rev_l1']['legacy_id'] == 'r1'
    assert rows['rev_l2a']['transaction_type'] == 'transfer'
    assert rows['rev_l2b']['currency'] == 'USD'
    # amountWithCharges wins over amount, comment is appended to the memo.
    assert rows['rev_l4']['amount'] == Decimal('-12.50')
    assert rows['rev_l4']['description'] == 'Shop | gift'


def test_parse_revolut_csv_books_credit_card_repayments_as_spending():
    # The card's purchases aren't exported, only the repayment pair into the CREDIT
    # pocket: the current-account leg becomes the spending, the card leg is dropped.
    headers = REVOLUT_HEADERS + ['account_type']
    text = csv_text(headers, [
        ['c1', 'c1a', 'TRANSFER', 'COMPLETED', '', '2026-03-28T10:00:00', '', 'To EUR', '-5486', '', 'EUR',
         'transfers', '', '', '', 'CURRENT'],
        ['c1', 'c1b', 'TRANSFER', 'COMPLETED', '', '2026-03-28T10:00:00', '', 'From EUR', '5486', '', 'EUR',
         'transfers', '', '', '', 'CREDIT'],
        ['v1', 'v1a', 'TRANSFER', 'COMPLETED', '', '2026-03-29T10:00:00', '', 'To pocket', '-1000', '', 'EUR',
         'transfers', '', '', '', 'CURRENT'],
        ['v1', 'v1b', 'TRANSFER', 'COMPLETED', '', '2026-03-29T10:00:00', '', 'From EUR', '1000', '', 'EUR',
         'transfers', '', '', '', 'SAVINGS'],
    ])
    result = ft.parse_revolut_csv(text)
    rows = {row['id_transaction']: row for row in result['rows']}

    assert result['skipped'] == {'CREDIT_CARD_POCKET': 1}
    assert set(rows) == {'rev_c1a', 'rev_v1a', 'rev_v1b'}
    repayment = rows['rev_c1a']
    assert (repayment['transaction_type'], repayment['amount']) == ('expense', Decimal('-54.86'))
    assert (repayment['description'], repayment['payee'], repayment['category_text']) == (
        ft.REVOLUT_CREDIT_REPAYMENT_TEXT, 'Revolut', '')
    # A move to a savings pocket is still an internal transfer.
    assert rows['rev_v1a']['transaction_type'] == rows['rev_v1b']['transaction_type'] == 'transfer'


# --- Trade Republic -------------------------------------------------------------

TR_HEADERS = ['id_transaction', 'date', 'type', 'amount', 'currency', 'category', 'description',
              'counterparty_name', 'name', 'symbol', 'shares', 'price', 'asset_class']


def test_parse_trade_republic_csv():
    text = csv_text(TR_HEADERS, [
        ['t1', '2026-02-01', 'TRANSFER_INBOUND', '500.00', 'EUR', '', 'Deposit', 'Me', '', '', '', '', ''],
        ['t2', '2026-02-02', 'BUY', '-100.00', 'EUR', '', 'Buy ETF', '', 'World ETF', 'ie00b4l5y983', '1.5',
         '66.67', 'FUND'],
        ['t3', '2026-02-03', 'CARD_TRANSACTION', '-9.99', 'EUR', '', 'Card', 'Store', '', '', '', '', ''],
        ['', '2026-02-04', 'BUY', '-1', 'EUR', '', '', '', '', '', '', '', ''],
    ])
    result = ft.parse_trade_republic_csv(text)
    types = {row['id_transaction']: row['transaction_type'] for row in result['rows']}

    assert types == {'tr_t1': 'income', 'tr_t2': 'transfer', 'tr_t3': 'expense'}
    assert result['skipped'] == {'NO_ID_OR_DATE': 1}
    [buy] = result['investment_rows']
    assert buy['symbol'] == 'IE00B4L5Y983'
    assert buy['amount'] == Decimal('100.00')


def test_parse_trade_republic_csv_investment_rows():
    headers = TR_HEADERS + ['fee', 'tax']
    text = csv_text(headers, [
        ['s1', '2026-03-01', 'SELL', '59.00', 'EUR', 'TRADING', 'Sell', '', 'World ETF', 'IE00B4L5Y983', '1',
         '60', 'FUND', '-1', ''],
        ['d1', '2026-03-02', 'DIVIDEND', '10.00', 'EUR', 'CASH', 'Dividend', '', 'World ETF', 'IE00B4L5Y983', '',
         '', '', '', '-1.90'],
        ['i1', '2026-03-03', 'INTEREST_PAYMENT', '5.00', 'EUR', 'CASH', 'Interest', '', '', '', '', '', '', '',
         '-0.95'],
        ['b1', '2026-03-04', 'BENEFITS_SAVEBACK', '15.00', 'EUR', 'CASH', 'Saveback', '', '', '', '', '', '', '',
         '-2.85'],
        ['p1', '2026-03-05', 'PRIVATE_MARKET_BUY', '-50.00', 'EUR', 'CASH', 'Prepay', '', 'ELTIF', 'LU0000000001',
         '', '', 'PRIVATE_FUND', '', ''],
    ])
    result = ft.parse_trade_republic_csv(text)
    types = {row['id_transaction']: row['transaction_type'] for row in result['rows']}

    # A sale moves money between the holding and cash: not income.
    assert types == {'tr_s1': 'transfer', 'tr_d1': 'income', 'tr_i1': 'income', 'tr_b1': 'income',
                     'tr_p1': 'transfer', 'tr_d1_tax': 'expense', 'tr_i1_tax': 'expense', 'tr_b1_tax': 'expense'}
    # The withheld tax leaves the cash account as its own expense row.
    amounts = {row['id_transaction']: row['amount'] for row in result['rows']}
    assert (amounts['tr_i1'], amounts['tr_i1_tax']) == (Decimal('5.00'), Decimal('-0.95'))
    assert [(row['operation'], row['fee'], row['tax']) for row in result['investment_rows']] == [
        ('SELL', '-1', ''),
        ('DIVIDEND', '', '-1.90'),
        ('INTEREST_PAYMENT', '', '-0.95'),
        ('BENEFITS_SAVEBACK', '', '-2.85'),
    ]


# --- B100 -----------------------------------------------------------------------

B100_HEADERS = ['Fecha de Operación', 'Fecha valor', 'Detalle', 'Concepto', 'Cantidad',
                'Saldo tras operación', 'Divisa', 'Tipo de Movimiento']


def test_parse_b100_csv():
    text = csv_text(B100_HEADERS, [
        ['05/01/2026', '05/01/2026', 'Transferencia recibida', 'Nomina', '1500.00', '1500.00', 'EUR', ''],
        ['06/01/2026', '06/01/2026', 'Move to save', 'Hucha', '-100.00', '1400.00', 'EUR', ''],
        ['07/01/2026', '07/01/2026', 'Pago', 'Super', '-20.00', '1380.00', 'EUR', ''],
        ['07/01/2026', '07/01/2026', 'Pago', 'Super', '-20.00', '1380.00', 'EUR', ''],
    ])
    result = ft.parse_b100_csv(text)
    rows = result['rows']

    # Moves into the savings pocket stay inside the (whole-bank) account: left out.
    assert [row['transaction_type'] for row in rows] == ['income', 'expense', 'expense']
    assert result['skipped'] == {'SAVINGS_POCKET': 1}
    assert rows[0]['date'] == '2026-01-05'
    # Identical rows stay distinct thanks to the occurrence index.
    assert rows[1]['id_transaction'] != rows[2]['id_transaction']


# --- Edenred --------------------------------------------------------------------

def test_parse_edenred_format_a(tmp_path):
    path = write_xlsx(tmp_path / 'Edenred Movimientos Cuenta Restaurante 20260101.xlsx', [
        ['Movimientos'],
        ['Fecha', 'Detalle', 'Importe'],
        [datetime(2026, 1, 2, 9, 0), 'RECARGA', 100],
        [datetime(2026, 1, 3, 13, 0), 'Bar Pepe - Madrid', 12.5],
        [datetime(2026, 1, 4, 13, 0), 'Bar Pepe - Devolucion', -2.5],
    ])
    result = ft.parse_edenred_xlsx(path, 'restaurant')
    rows = result['rows']

    assert [(row['transaction_type'], row['amount']) for row in rows] == [
        ('income', Decimal('100.00')),
        ('expense', Decimal('-12.50')),
        # A refund (negative charge) must come back as money in, not more spending.
        ('income', Decimal('2.50')),
    ]
    assert rows[1]['payee'] == 'Bar Pepe'
    assert ft.parse_edenred_xlsx(path, 'movilidad')['rows'] == []


def test_parse_edenred_format_b(tmp_path):
    path = write_xlsx(tmp_path / 'Edenred Movimientos Cuenta Movilidad 20250101.xlsx', [
        ['Tipo de Operación', 'Monto', 'Fecha'],
        ['Recarga', 40, datetime(2025, 1, 2)],
        ['Compra', -7.3, datetime(2025, 1, 3)],
    ])
    rows = ft.parse_edenred_xlsx(path, 'movilidad')['rows']
    assert [(row['transaction_type'], row['amount']) for row in rows] == [
        ('income', Decimal('40.00')),
        ('expense', Decimal('-7.30')),
    ]


def test_edenred_format_b_columns_are_found_by_name(tmp_path):
    # Later exports gained card, user and merchant columns, and an operation date.
    path = write_xlsx(tmp_path / 'Edenred Movimientos Cuenta Movilidad 20310106.xlsx', [
        ['Num. Tarjeta', 'Usuario', 'Afiliado', 'Tipo de Operación', 'Fecha Operación', 'Monto', 'Fecha Ejecución'],
        [123, 'Someone', 'Metro', 'Transacción', datetime(2026, 10, 14), -31.5, datetime(2026, 10, 15)],
        [123, 'Someone', '', 'Crédito', datetime(2026, 10, 22), 41.17, datetime(2026, 10, 22)],
    ])
    rows = ft.parse_edenred_xlsx(path, 'movilidad')['rows']
    # Mobility rows keep the execution date of the earlier exports, so their ids don't change.
    assert [(row['date'], row['transaction_type'], row['amount']) for row in rows] == [
        ('2026-10-15', 'expense', Decimal('-31.50')),
        ('2026-10-22', 'income', Decimal('41.17')),
    ]
    restaurant = write_xlsx(tmp_path / 'Edenred Movimientos Cuenta Restaurante 20310106.xlsx', [
        ['Num. Tarjeta', 'Usuario', 'Afiliado', 'Tipo de Operación', 'Fecha Operación', 'Monto', 'Fecha Ejecución'],
        [456, 'Someone', 'Bar', 'Transacción', datetime(2026, 10, 14), -9.5, datetime(2026, 10, 15)],
    ])
    assert [row['date'] for row in ft.parse_edenred_xlsx(restaurant, 'restaurant')['rows']] == ['2026-10-14']


def test_edenred_unknown_format_b_columns_are_an_error(tmp_path):
    path = write_xlsx(tmp_path / 'Edenred Movimientos Cuenta Movilidad 20310106.xlsx', [
        ['Num. Tarjeta', 'Importe', 'Cuándo'],
        [123, -5, datetime(2026, 10, 14)],
    ])
    with pytest.raises(ValueError, match='unknown Edenred export columns'):
        ft.parse_edenred_xlsx(path, 'movilidad')


def test_edenred_format_b_fills_in_before_and_after_format_a(tmp_path):
    write_xlsx(tmp_path / 'Edenred Movimientos Cuenta Movilidad 20260612.xlsx', [
        ['Movimientos'],
        ['Fecha', 'Detalle', 'Importe'],
        [datetime(2026, 3, 13, 9, 0), 'CITY TRANSIT - Town', 2],
        [datetime(2026, 6, 6, 9, 0), 'CITY TRANSIT - Town', 3],
    ])
    path = write_xlsx(tmp_path / 'Edenred Movimientos Cuenta Movilidad 20310106.xlsx', [
        ['Tipo de Operación', 'Monto', 'Fecha Ejecución'],
        ['Crédito', 100, datetime(2025, 12, 24)],
        ['Transacción', -2, datetime(2026, 3, 13)],
        ['Transacción', -3, datetime(2026, 6, 6)],
        ['Transacción', -31.5, datetime(2026, 10, 15)],
    ])
    result = ft.parse_edenred_xlsx(path, 'movilidad')
    # Only the dates the Movimientos export covers come from it; the rest from here.
    assert [row['date'] for row in result['rows']] == ['2025-12-24', '2026-10-15']
    assert result['skipped'] == {'COVERED_BY_FORMAT_A': 2}


# --- Iberia Cards ---------------------------------------------------------------

def test_parse_iberia_cards_xlsx(tmp_path):
    path = write_xlsx(tmp_path / 'extracto01012026.xlsx', [
        ['Extracto'],
        ['N°', None, 'FECHA OPERACIÓN', 'COMERCIO', 'IMPORTE DIVISA', 'IMPORTE EUROS'],
        [1, None, datetime(2025, 12, 1), 'AMAZON', None, 30.0],
        [2, None, '02/12/2025', 'REFUND SHOP', None, -5.0],
        [None, None, None, None, None, None],
        [None, None, None, 'TOTAL A CARGAR', None, 25.0],
        [3, None, datetime(2025, 12, 9), 'NOT IN A TABLE', None, 1.0],
    ])
    rows = ft.parse_iberia_cards_xlsx(path)['rows']
    assert [(row['date'], row['transaction_type'], row['amount']) for row in rows] == [
        ('2025-12-01', 'expense', Decimal('-30.00')),
        ('2025-12-02', 'income', Decimal('5.00')),
    ]


# --- Mintos ---------------------------------------------------------------------

def test_parse_mintos_xlsx(tmp_path):
    path = write_xlsx(tmp_path / 'Mintos 01_01_2026.xlsx', [
        ['Date', 'Transaction Type', 'Amount', 'Currency'],
        [datetime(2025, 6, 1), 'Deposits', 1000, 'EUR'],
        [datetime(2025, 6, 2), 'Investment', -900, 'EUR'],
        [datetime(2025, 7, 1), 'Interest received', 12.34, 'EUR'],
        [datetime(2025, 7, 1), 'Tax withholding', -1.2, 'EUR'],
        # Fractions of a cent: they add up, rather than rounding to nothing one by one.
        *[[datetime(2025, 7, 2), 'Interest received', 0.004, 'EUR'] for _ in range(10)],
        [datetime(2025, 7, 15), 'Bonus', 25, 'EUR'],
        [datetime(2025, 7, 20), 'Withdrawal', -100.5, 'EUR'],
        [datetime(2025, 8, 1), 'Something new', 5, 'EUR'],
    ])
    result = ft.parse_mintos_xlsx(path)

    assert result['total_deposits'] == Decimal('1000.00')
    assert result['total_withdrawals'] == Decimal('100.50')
    assert result['net_earnings'] == Decimal('36.18')
    assert result['current_total_value'] == Decimal('935.68')
    assert result['outstanding_principal'] == Decimal('900.00')
    assert [(flow['operation_type'], flow['date'], flow['amount']) for flow in result['flows']] == [
        ('deposit', '2025-06-01', Decimal('1000.00')),
        ('withdrawal', '2025-07-20', Decimal('100.50')),
    ]
    # The statement spans its rows of any type, including unknown ones.
    assert (result['date_from'], result['statement_end_date']) == ('2025-06-01', '2025-08-01')
    assert result['skipped'] == {'UNKNOWN_TYPE:Something new': 1}
