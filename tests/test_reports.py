import asyncio
import csv
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tbank_stats.evening import evening_report
from tbank_stats.ledger import import_statement, summary
from tbank_stats.statement import StatementError

HEADER = ('Дата операции', 'Дата платежа', 'Номер карты', 'Статус', 'Сумма операции',
          'Валюта операции', 'Сумма платежа', 'Валюта платежа', 'Кэшбэк', 'Категория', 'MCC', 'Описание')


def row(when, amount, category='Продукты', *, status='OK', currency='RUB', original=None):
    orig_amount, orig_currency = original or (amount, currency)
    return (when, '', '*9876', status, orig_amount, orig_currency, amount, currency, '', category,
            '', 'Тестовый магазин; без персональных данных')


class Reports(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        self.db = folder / 'private dir' / 'db.sqlite3'
        self.plan = folder / 'plan.json'
        self.source = folder / 'operations.csv'

    def export(self, rows, *, encoding='utf-8-sig', delimiter=';'):
        with self.source.open('w', encoding=encoding, newline='') as stream:
            writer = csv.writer(stream, delimiter=delimiter, quoting=csv.QUOTE_ALL)
            writer.writerow(HEADER)
            writer.writerows(rows)

    def configure(self, *, minimum=450000, due='2026-02-25', target=1200000, month='2026-02'):
        self.plan.write_text(json.dumps({
            'monthly_budget': {'month': month, 'expected_income_minor': 8000000,
                               'credit_payment_target_minor': target, 'reserve_minor': 500000},
            'credit_card': {'updated_on': '2026-02-01', 'debt_minor': 6500000,
                            'minimum_due_minor': minimum, 'due_on': due},
        }), encoding='utf-8')

    def test_overlap_preserves_identical_purchases_and_excludes_failed_and_transfers(self):
        purchase = row('08.02.2026 14:25', '-1\u00a0250,50', original=('-15.30', 'USD'))
        self.export([purchase, purchase, row('08.02.2026 16:00', '-50', currency='USD'),
                     row('08.02.2026 19:00', '-6000', 'Переводы'),
                     row('08.02.2026 19:01', '6000', 'Переводы'),
                     row('08.02.2026 19:10', '3000', 'Зарплата'),
                     row('08.02.2026 19:11', '-1000', status='FAILED')], encoding='cp1251')
        self.assertEqual(import_statement(self.db, self.source), {'inserted': 6, 'duplicates': 0, 'skipped': 1})
        utf_purchase = row('08.02.2026 14:25', '−1\u202f250,50', original=('-15.30', 'USD'))
        self.export([utf_purchase, utf_purchase, row('09.02.2026 00:01', '-100.00', 'Такси')], delimiter=',')
        self.assertEqual(import_statement(self.db, self.source), {'inserted': 1, 'duplicates': 2, 'skipped': 0})
        totals = summary(self.db, date(2026, 2, 8), date(2026, 2, 8))['currencies']
        self.assertEqual(totals['RUB']['expenses_minor'], 250100)
        self.assertEqual(totals['RUB']['income_minor'], 300000)
        self.assertEqual(totals['RUB']['transfers_out_minor'], 600000)
        self.assertEqual(totals['RUB']['transfers_in_minor'], 600000)
        self.assertEqual(totals['USD']['expenses_minor'], 5000)

    def test_invalid_export_rolls_back_even_after_valid_rows(self):
        self.export([row('01.02.2026 15:00', '-450')])
        import_statement(self.db, self.source, date(2026, 2, 1), date(2026, 2, 1))
        self.export([row('02.02.2026 15:00', '-900'), row('03.02.2026 19:00', '-2.001')])
        with self.assertRaisesRegex(StatementError, 'Строка 3'):
            import_statement(self.db, self.source, date(2026, 2, 2), date(2026, 2, 3))
        self.assertEqual(summary(self.db, date(2026, 2, 2), date(2026, 2, 3))['currencies'], {})
        self.export([row('05.02.2026 01:00', '-900')])
        with self.assertRaisesRegex(StatementError, 'за пределами'):
            import_statement(self.db, self.source, date(2026, 2, 2), date(2026, 2, 4))

    def test_confirmed_empty_day_does_not_hide_gap_in_month(self):
        day = date(2026, 2, 8)
        self.configure()
        self.export([])
        import_statement(self.db, self.source, day, day)
        report = evening_report(self.db, self.plan, day)
        self.assertTrue(report['confirmed_today'])
        self.assertFalse(report['confirmed_month_to_date'])
        self.assertEqual(report['today'], {})
        self.assertIsNone(report['monthly_budget']['remaining_minor'])
        self.assertEqual(report['next_action'], 'refresh_bank_export')
        self.export([row('02.02.2026 13:15', '-65 000,00')])
        import_statement(self.db, self.source, date(2026, 2, 1), date(2026, 2, 7))
        report = evening_report(self.db, self.plan, day)
        self.assertTrue(report['confirmed_month_to_date'])
        self.assertEqual(report['monthly_budget']['remaining_minor'], -200000)
        self.assertEqual(report['monthly_budget']['per_day_from_tomorrow_minor'], 0)
        self.assertEqual(report['next_action'], 'review_nonessential_spending')

    def test_credit_due_takes_priority_and_month_end_has_no_daily_divisor(self):
        self.configure(due='2026-02-27')
        self.export([])
        month_end = date(2026, 2, 28)
        import_statement(self.db, self.source, date(2026, 2, 1), month_end)
        report = evening_report(self.db, self.plan, month_end)
        self.assertEqual(report['credit_card']['days_until_due'], -1)
        self.assertEqual(report['next_action'], 'verify_minimum_payment')
        self.assertEqual(report['monthly_budget']['remaining_minor'], 6300000)
        self.assertIsNone(report['monthly_budget']['per_day_from_tomorrow_minor'])
        next_month = evening_report(self.db, self.plan, date(2026, 3, 1))
        self.assertIsNone(next_month['monthly_budget'])
        self.assertEqual(next_month['next_action'], 'verify_minimum_payment')

    def test_daily_allowance_reserves_credit_and_cash_buffer(self):
        day = date(2026, 2, 8)
        self.configure()
        self.export([row('08.02.2026 19:00', '-3 000,01')])
        import_statement(self.db, self.source, date(2026, 2, 1), day)
        budget = evening_report(self.db, self.plan, day)['monthly_budget']
        self.assertEqual(budget['remaining_minor'], 5999999)
        self.assertEqual(budget['per_day_from_tomorrow_minor'], 299999)

    def test_cli_import_to_stdio_evening_report(self):
        async def run():
            today = datetime.now(ZoneInfo('Europe/Moscow')).date()
            self.plan.write_text(json.dumps({'credit_card': {'updated_on': today.isoformat(),
                'debt_minor': 12500, 'minimum_due_minor': 500, 'due_on': today.isoformat()}}), encoding='utf-8')
            self.export([row(today.strftime('%d.%m.%Y') + ' 19:00', '-24,02')])
            base = [sys.executable, '-m', 'tbank_stats.cli', '--db', str(self.db)]
            imported = subprocess.run([*base, 'import', str(self.source), '--since', today.isoformat(),
                                       '--through', today.isoformat()], capture_output=True, check=True, timeout=5)
            self.assertEqual(json.loads(imported.stdout)['inserted'], 1)
            params = StdioServerParameters(command=base[0], args=[*base[1:], 'serve', '--plan', str(self.plan)])
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                    self.assertTrue(tools['tbank_evening_report'].annotations.readOnlyHint)
                    response = await session.call_tool('tbank_evening_report', {})
                    self.assertFalse(response.isError, response.content)
                    report = response.structuredContent
                    self.assertTrue(report['confirmed_today'])
                    self.assertEqual(report['today']['RUB']['expenses_minor'], 2402)
                    self.assertEqual(report['next_action'], 'verify_minimum_payment')
                    allowance = await session.call_tool('tbank_daily_budget', {'limit_minor': 10000})
                    self.assertFalse(allowance.isError, allowance.content)
                    self.assertEqual(allowance.structuredContent['spent_minor'], 2402)
                    invalid = await session.call_tool('tbank_summary', {'top': 31})
                    self.assertTrue(invalid.isError)
        asyncio.run(asyncio.wait_for(run(), timeout=12))
