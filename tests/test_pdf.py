import asyncio
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

from tbank_stats import source
from tbank_stats.pdf import parse_text, Statement
from tbank_stats.store import import_statement, snapshot
from tbank_stats.zenmoney import Snapshot, Transaction, ZenMoneyError

HEADER = """Справка о движении средств
Движение средств за период с 01.11.2026 по 09.12.2026
Дата и время Дата Сумма в валюте Сумма операции Описание Номер
операции списания операции в валюте карты операции карты
"""

BODY = """08.12.2026 15:43 08.12.2026 15:43 -220.00 ₽ -220.00 ₽ Оплата в NETMONET 7652
07.12.2026 07.12.2026 -546.00 ₽ -546.00 ₽ Оплата в YANDEX*4121*GO 7652
19:59 21:09 Moskva RUS
06.12.2026 06.12.2026 -1 113.00 ₽ -1 113.00 ₽ Оплата в Сервисы Яндекса 7652
06.12.2026 06.12.2026 +1 800.00 ₽ +1 800.00 ₽ Перевод себе 7652
05.12.2026 05.12.2026 -5 000.00 ₽ -5 000.00 ₽ Внешний перевод по номеру телефона 7652
Пополнения: 10 000,00 ₽ Расходы: 7 879,00 ₽
С уважением, Банк
"""


class Pdf(unittest.TestCase):
    def test_rows_amounts_income_and_transfers(self):
        operations = parse_text(HEADER + BODY, datetime(2026, 12, 9, 0, 36))
        self.assertEqual(len(operations), 5)
        self.assertEqual(operations[0].amount_minor, -22000)
        self.assertEqual(operations[1].category, 'YANDEX*4121*GO Moskva RUS')
        self.assertEqual(operations[2].amount_minor, -111300)
        self.assertTrue(operations[3].transfer)
        self.assertEqual(operations[3].amount_minor, 180000)
        self.assertFalse(operations[4].transfer)
        self.assertNotIn('Пополнения', operations[-1].category)

    def test_missing_period_is_rejected_by_reader(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'x.pdf'
            path.write_bytes(b'not a pdf')
            with self.assertRaises(ZenMoneyError):
                from tbank_stats.pdf import read_pdf

                read_pdf(path)


class Store(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / 'manual.sqlite3'
        self.statement = Statement(datetime(2026, 11, 1), datetime(2026, 12, 9),
                                   datetime(2026, 12, 9, 0, 36),
                                   parse_text(HEADER + BODY, datetime(2026, 12, 9, 0, 36)))

    def test_reimport_deduplicates_and_keeps_coverage(self):
        self.assertEqual(import_statement(self.db, self.statement)['inserted'], 5)
        self.assertEqual(import_statement(self.db, self.statement)['duplicates'], 5)
        snapshot_value = snapshot(self.db, date(2026, 12, 1), date(2026, 12, 9))
        self.assertEqual(len(snapshot_value.transactions), 5)
        self.assertEqual(snapshot_value.data_as_of, '2026-12-09T00:36')
        self.assertEqual(len(snapshot(self.db, date(2026, 11, 1), date(2026, 11, 30)).transactions), 0)

    def test_missing_database_explains_import(self):
        with self.assertRaisesRegex(ZenMoneyError, 'import'):
            snapshot(Path('/nonexistent/manual.sqlite3'), date(2026, 12, 1), date(2026, 12, 9))


class Source(unittest.TestCase):
    def test_files_mode_skips_zenmoney(self):
        expected = Snapshot((), '2026-12-09', 'RUB')
        with mock.patch.dict('os.environ', {'TBANK_SOURCE': 'files'}), \
                mock.patch.object(source, 'snapshot', return_value=expected) as local:
            self.assertIs(asyncio.run(source.load_snapshot(date(2026, 12, 1), date(2026, 12, 9))), expected)
            local.assert_called_once()

    def test_auto_mode_without_token_reads_files(self):
        expected = Snapshot((), '2026-12-09', 'RUB')
        with mock.patch.dict('os.environ', {}, clear=True), \
                mock.patch.object(source, 'token_available', return_value=False), \
                mock.patch.object(source, 'snapshot', return_value=expected):
            self.assertIs(asyncio.run(source.load_snapshot(date(2026, 12, 1), date(2026, 12, 9))), expected)


class Inbox(unittest.TestCase):
    def test_unchanged_pdf_is_skipped_by_digest(self):
        from tbank_stats import store

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            inbox = root / 'inbox'
            inbox.mkdir()
            pdf = inbox / 'statement.pdf'
            pdf.write_bytes(b'content')
            db = root / 'manual.sqlite3'
            statement = Statement(datetime(2026, 11, 1), datetime(2026, 12, 9),
                                  datetime(2026, 12, 9, 0, 36), ())
            with mock.patch('tbank_stats.pdf.read_pdf', return_value=statement) as reader, \
                    mock.patch.object(store, 'import_statement') as importer:
                self.assertEqual(store.import_inbox(db, inbox), {'imported': 1, 'unchanged': 0})
                self.assertEqual(store.import_inbox(db, inbox), {'imported': 0, 'unchanged': 1})
                self.assertEqual(reader.call_count, 1)
                self.assertEqual(importer.call_count, 1)
