import hashlib
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import date
from pathlib import Path

from .pdf import Statement
from .zenmoney import Snapshot, Transaction, ZenMoneyError

DEFAULT_DB = Path.home() / '.openbot-tbank-stats' / 'manual.sqlite3'
INBOX = Path.home() / '.openbot-tbank-stats' / 'inbox'


def _connect(db: Path) -> sqlite3.Connection:
    db.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.execute('''CREATE TABLE IF NOT EXISTS operations (
        identity TEXT NOT NULL, occurrence INTEGER NOT NULL,
        day TEXT NOT NULL, currency TEXT NOT NULL, amount INTEGER NOT NULL,
        category TEXT NOT NULL, transfer INTEGER NOT NULL,
        PRIMARY KEY (identity, occurrence)) WITHOUT ROWID''')
    conn.execute('CREATE INDEX IF NOT EXISTS operations_day ON operations (day)')
    conn.execute('''CREATE TABLE IF NOT EXISTS coverage (
        start TEXT NOT NULL, end TEXT NOT NULL,
        generated_at TEXT NOT NULL, PRIMARY KEY (start, end)) WITHOUT ROWID''')
    return conn


def import_statement(db: Path, statement: Statement) -> dict:
    inserted = duplicates = 0
    seen: Counter[str] = Counter()
    with closing(_connect(db)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        for operation in statement.transactions:
            seen[operation.identity] += 1
            cursor = conn.execute('''INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(identity, occurrence) DO NOTHING''',
                (operation.identity, seen[operation.identity], operation.day,
                 operation.currency, operation.amount_minor, operation.category,
                 operation.transfer))
            inserted += 1 if cursor.rowcount else 0
            duplicates += 0 if cursor.rowcount else 1
        conn.execute('''INSERT INTO coverage VALUES (?, ?, ?)
            ON CONFLICT(start, end) DO UPDATE SET generated_at =
            CASE WHEN excluded.generated_at > coverage.generated_at
            THEN excluded.generated_at ELSE coverage.generated_at END''',
            (statement.start.date().isoformat(), statement.end.date().isoformat(),
             statement.generated_at.isoformat(timespec='minutes')))
    return {'inserted': inserted, 'duplicates': duplicates,
            'period': [statement.start.date().isoformat(), statement.end.date().isoformat()]}


def snapshot(db: Path, start: date, end: date) -> Snapshot:
    if not db.is_file():
        raise ZenMoneyError('Нет данных. Импортируйте PDF: tbank-stats import <файл>.')
    with closing(sqlite3.connect(f'{db.resolve().as_uri()}?mode=ro', uri=True)) as conn, conn:
        conn.execute('BEGIN')
        rows = conn.execute('''SELECT day, currency, amount, category, transfer
            FROM operations WHERE day BETWEEN ? AND ? ORDER BY day''',
            (start.isoformat(), end.isoformat())).fetchall()
        covering = conn.execute('''SELECT MAX(generated_at) FROM coverage
            WHERE start <= ? AND end >= ?''', (start.isoformat(), end.isoformat())).fetchone()[0]
        latest = conn.execute('SELECT MAX(generated_at) FROM coverage').fetchone()[0]
    data_as_of = covering or latest
    operations = tuple(Transaction(day, currency, amount, category, bool(transfer))
                       for day, currency, amount, category, transfer in rows)
    return Snapshot(operations, data_as_of, 'RUB')


def import_inbox(db: Path, inbox: Path = INBOX) -> dict:
    if not inbox.is_dir():
        return {'imported': 0, 'unchanged': 0}
    with closing(_connect(db)) as conn, conn:
        conn.execute('CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, digest TEXT NOT NULL)')
        known = dict(conn.execute('SELECT path, digest FROM files'))
    from .pdf import read_pdf

    imported = unchanged = 0
    for path in sorted(inbox.glob('*.pdf')):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if known.get(str(path)) == digest:
            unchanged += 1
            continue
        import_statement(db, read_pdf(path))
        with closing(_connect(db)) as conn, conn:
            conn.execute('INSERT INTO files VALUES (?, ?) ON CONFLICT(path) DO UPDATE SET digest = excluded.digest',
                         (str(path), digest))
        imported += 1
    return {'imported': imported, 'unchanged': unchanged}
