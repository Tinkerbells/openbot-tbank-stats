import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tbank_stats import zenmoney
from tbank_stats.report import evening, summary
from tbank_stats.zenmoney import Snapshot, Transaction, ZenMoneyError, _date_args, _records, _transaction


class Normalization(unittest.TestCase):
    def test_schema_names_dates_and_keeps_first_date_out_of_the_end(self):
        schema = {'properties': {'dateFrom': {'type': 'string'}, 'dateTo': {'type': 'string'},
                                 'accountId': {'type': 'string'}}}
        self.assertEqual(_date_args(schema, date(2026, 2, 1), date(2026, 2, 8)),
                         {'dateFrom': '2026-02-01', 'dateTo': '2026-02-08'})

    def test_schema_without_date_fields_calls_without_arguments(self):
        self.assertEqual(_date_args({'properties': {'account': {'type': 'string'}}},
                                    date(2026, 2, 1), date(2026, 2, 8)), {})

    def test_records_unwraps_nested_envelopes(self):
        payload = {'data': {'result': {'transactions': [{'id': 1}, {'id': 2}]}}}
        self.assertEqual(_records(payload, ('transactions',)), [{'id': 1}, {'id': 2}])

    def test_ids_resolve_to_titles_and_transfers_are_flagged(self):
        titles = {'t-food': 'Продукты', 't-tr': 'Переводы'}
        food = _transaction({'date': '2026-02-08T19:00:00+03:00', 'outcome': '1 250,50',
                             'instrument': 'RUB', 'tag': ['t-food']}, titles, 'RUB')
        self.assertEqual(food, Transaction('2026-02-08', 'RUB', -125050, 'Продукты', False))
        transfer = _transaction({'date': '2026-02-08', 'outcome': 6000,
                                 'tag': ['t-tr'], 'transferId': 'x'}, titles, 'RUB')
        self.assertEqual(transfer, Transaction('2026-02-08', 'RUB', -600000, 'Переводы', True))

    def test_zero_and_deleted_rows_are_dropped(self):
        self.assertIsNone(_transaction({'date': '2026-02-08', 'outcome': 0, 'income': 0}, {}, 'RUB'))
        self.assertIsNone(_transaction({'date': '2026-02-08', 'outcome': 10, 'deleted': True}, {}, 'RUB'))


class Aggregation(unittest.TestCase):
    def setUp(self):
        self.snapshot = Snapshot((
            Transaction('2026-02-08', 'RUB', -45000, 'Продукты', False),
            Transaction('2026-02-08', 'RUB', -10000, 'Такси', False),
            Transaction('2026-02-07', 'RUB', -10000, 'Продукты', False),
            Transaction('2026-02-01', 'RUB', 300000, 'Зарплата', False),
            Transaction('2026-02-08', 'RUB', -600000, 'Переводы', True),
            Transaction('2026-02-08', 'RUB', 600000, 'Переводы', True),
            Transaction('2026-02-08', 'USD', -5000, 'Кафе', False),
        ), '2026-02-08', 'RUB')

    def test_day_totals_keep_currencies_and_transfers_apart(self):
        day = summary(self.snapshot, date(2026, 2, 8), date(2026, 2, 8))['currencies']
        self.assertEqual(day['RUB']['expenses_minor'], 55000)
        self.assertEqual(day['RUB']['transfers_out_minor'], 600000)
        self.assertEqual(day['RUB']['income_minor'], 0)
        self.assertEqual(day['USD']['expenses_minor'], 5000)

    def test_top_categories_merge_and_limit(self):
        month = summary(self.snapshot, date(2026, 2, 1), date(2026, 2, 8), top=1)['currencies']['RUB']
        self.assertEqual(month['top_categories'], [{'category': 'Продукты', 'expenses_minor': 55000}])
        self.assertEqual(month['net_minor'], 235000)


class Evening(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.plan = Path(temp.name) / 'plan.json'
        self.plan.write_text(json.dumps({
            'monthly_budget': {'month': '2026-02', 'expected_income_minor': 8000000,
                               'credit_payment_target_minor': 1200000, 'reserve_minor': 500000},
            'credit_card': {'updated_on': '2026-02-01', 'debt_minor': 6500000,
                            'minimum_due_minor': 450000, 'due_on': '2026-02-25'},
        }), encoding='utf-8')
        self.snapshot = Snapshot((
            Transaction('2026-02-08', 'RUB', -300001, 'Продукты', False),
            Transaction('2026-02-08', 'RUB', -65000, 'Такси', False),
        ), '2026-02-08', 'RUB')

    def test_fresh_data_yields_remaining_and_daily_allowance(self):
        report = evening(self.snapshot, self.plan, date(2026, 2, 8))
        self.assertTrue(report['confirmed_today'])
        budget = report['monthly_budget']
        self.assertEqual(budget['recorded_expenses_minor'], 365001)
        self.assertEqual(budget['remaining_minor'], 5934999)
        self.assertEqual(budget['per_day_from_tomorrow_minor'], 296749)
        self.assertEqual(report['next_action'], 'review_credit_payment_target')

    def test_missing_sync_hour_marks_budget_provisional(self):
        stale = Snapshot(self.snapshot.transactions, '2026-02-07', 'RUB')
        report = evening(stale, self.plan, date(2026, 2, 8))
        self.assertFalse(report['confirmed_today'])
        self.assertIsNone(report['monthly_budget']['remaining_minor'])
        self.assertEqual(report['next_action'], 'refresh_statement')

    def test_due_card_wins_over_stale_data(self):
        snapshot = Snapshot((), '2026-02-07', 'RUB')
        report = evening(snapshot, self.plan, date(2026, 2, 23))
        self.assertEqual(report['next_action'], 'verify_minimum_payment')
        self.assertEqual(report['credit_card']['days_until_due'], 2)

    def test_last_day_has_no_daily_divisor_and_next_month_drops_budget(self):
        report = evening(self.snapshot, self.plan, date(2026, 2, 28))
        self.assertIsNone(report['monthly_budget']['per_day_from_tomorrow_minor'])
        march = evening(self.snapshot, self.plan, date(2026, 3, 1))
        self.assertIsNone(march['monthly_budget'])


class Token(unittest.TestCase):
    def test_environment_wins_and_whitespace_is_rejected(self):
        with mock.patch.dict(os.environ, {'ZENMONEY_TOKEN': 'secret'}), \
                mock.patch.object(zenmoney, 'TOKEN_FILE', Path('/nonexistent')):
            self.assertEqual(zenmoney.load_token(), 'secret')
        with mock.patch.dict(os.environ, {'ZENMONEY_TOKEN': 'two words'}):
            with self.assertRaisesRegex(ZenMoneyError, 'пробелы'):
                zenmoney.load_token()

    def test_missing_token_explains_the_bot_command(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(zenmoney, 'TOKEN_FILE', Path(folder) / 'token'):
            with self.assertRaisesRegex(ZenMoneyError, '/mcp_token'):
                zenmoney.load_token()


class Server(unittest.TestCase):
    def test_stdio_tool_reports_missing_token_instead_of_failing(self):
        async def run():
            base = [sys.executable, '-m', 'tbank_stats.cli']
            with tempfile.TemporaryDirectory() as home:
                environment = {key: value for key, value in os.environ.items()
                               if key not in {'ZENMONEY_TOKEN', 'HOME'}}
                environment['HOME'] = home
                environment['TBANK_SOURCE'] = 'zenmoney'
                parameters = StdioServerParameters(command=base[0], args=[*base[1:], 'serve'],
                                                   env=environment)
                async with stdio_client(parameters) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        names = {tool.name for tool in (await session.list_tools()).tools}
                        self.assertEqual(names, {'tbank_summary', 'tbank_daily_budget',
                                                 'tbank_evening_report'})
                        response = await session.call_tool('tbank_evening_report', {})
                        self.assertTrue(response.isError)
                        self.assertIn('/mcp_token', response.content[0].text)
        asyncio.run(asyncio.wait_for(run(), timeout=12))
