import sqlite3
from collections import Counter
from contextlib import closing
from datetime import date
from pathlib import Path

from .statement import StatementError, read_statement


def import_statement(db: Path, source: Path, since: date | None = None,
                     through: date | None = None) -> dict:
    if (since is None) != (through is None) or (since and through and since > through):
        raise StatementError('Укажите --since и --through вместе, от ранней даты к поздней.')
    start = since.isoformat() if since else None
    end = through.isoformat() if through else None
    db.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    inserted, duplicates, skipped = 0, 0, 0
    occurrences: Counter[bytes] = Counter()
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('''CREATE TABLE IF NOT EXISTS operations (
            fingerprint BLOB NOT NULL, occurrence INTEGER NOT NULL,
            day TEXT NOT NULL, currency TEXT NOT NULL, amount INTEGER NOT NULL,
            category TEXT NOT NULL, transfer INTEGER NOT NULL,
            PRIMARY KEY (fingerprint, occurrence)
        ) WITHOUT ROWID''')
        conn.execute('CREATE INDEX IF NOT EXISTS operations_day ON operations (day)')
        conn.execute('''CREATE TABLE IF NOT EXISTS imports (
            last_import_at TEXT NOT NULL
        )''')
        conn.execute('''CREATE TABLE IF NOT EXISTS confirmed_ranges (
            start TEXT NOT NULL, end TEXT NOT NULL, PRIMARY KEY (start, end)
        ) WITHOUT ROWID''')
        for op in read_statement(source):
            if op is None:
                skipped += 1
                continue
            if start is not None and not start <= op.day <= end:
                raise StatementError('В CSV есть операции за пределами периода --since / --through.')
            occurrences[op.fingerprint] += 1
            result = conn.execute('''INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(fingerprint, occurrence) DO NOTHING''',
                (op.fingerprint, occurrences[op.fingerprint], op.day, op.currency,
                 op.amount, op.category, op.transfer))
            if result.rowcount:
                inserted += 1
            else:
                duplicates += 1
        if not (inserted or duplicates or start is not None):
            raise StatementError('В CSV нет успешных операций. Для полной выгрузки без операций укажите период.')
        if start is not None:
            conn.execute('INSERT OR IGNORE INTO confirmed_ranges VALUES (?, ?)', (start, end))
        conn.execute('DELETE FROM imports')
        conn.execute("INSERT INTO imports VALUES (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))")
    return {'inserted': inserted, 'duplicates': duplicates, 'skipped': skipped}


def _coverage(conn: sqlite3.Connection) -> dict:
    first = conn.execute('SELECT MIN(day) FROM operations').fetchone()[0]
    last = conn.execute('SELECT MAX(day) FROM operations').fetchone()[0]
    last_import = conn.execute('SELECT last_import_at FROM imports').fetchone()[0]
    confirmed = conn.execute('SELECT MAX(end) FROM confirmed_ranges').fetchone()[0]
    return {'first_operation': first, 'last_operation': last, 'last_import_at_utc': last_import,
            'confirmed_through': confirmed}


def open_readonly(db: Path) -> sqlite3.Connection:
    if not db.is_file():
        raise StatementError('Сначала импортируйте CSV Т-Банка командой tbank-stats import.')
    try:
        conn = sqlite3.connect(f'{db.resolve().as_uri()}?mode=ro', uri=True)
    except sqlite3.Error:
        raise StatementError('Не удалось открыть локальную базу.') from None
    return conn


def summary(db: Path, start: date, end: date, top: int = 10) -> dict:
    if start > end:
        raise ValueError('Дата начала позже даты окончания.')
    with closing(open_readonly(db)) as conn, conn:
        conn.execute('BEGIN')
        return {'start': start.isoformat(), 'end': end.isoformat(), 'data': _coverage(conn),
                'currencies': _totals(conn, start, end, top)}


def _totals(conn: sqlite3.Connection, start: date, end: date, top: int) -> dict:
    groups = conn.execute('''SELECT currency, category, transfer, COUNT(*),
        SUM(CASE WHEN amount < 0 THEN -amount ELSE 0 END),
        SUM(CASE WHEN amount > 0 THEN amount ELSE 0 END)
        FROM operations WHERE day BETWEEN ? AND ? GROUP BY currency, category, transfer''',
        (start.isoformat(), end.isoformat()))
    totals: dict[str, dict] = {}
    for currency, category, transfer, count, outgoing, incoming in groups:
        if currency not in totals:
            totals[currency] = {
                'expenses_minor': 0, 'income_minor': 0, 'transfers_out_minor': 0,
                'transfers_in_minor': 0, 'operation_count': 0, 'top_categories': [],
            }
        entry = totals[currency]
        entry['operation_count'] += count
        if transfer:
            entry['transfers_out_minor'] += outgoing
            entry['transfers_in_minor'] += incoming
        else:
            entry['expenses_minor'] += outgoing
            entry['income_minor'] += incoming
            if outgoing:
                entry['top_categories'].append({'category': category, 'expenses_minor': outgoing})
    for entry in totals.values():
        categories = entry['top_categories']
        categories.sort(key=lambda cat: (-cat['expenses_minor'], cat['category']))
        del categories[top:]
        entry['net_minor'] = entry['income_minor'] - entry['expenses_minor']
    return totals


def month_budget(db: Path, as_of: date, limit_minor: int) -> dict:
    from calendar import monthrange

    start = as_of.replace(day=1)
    yesterday = date.fromordinal(as_of.toordinal() - 1)
    with closing(open_readonly(db)) as conn, conn:
        conn.execute('BEGIN')
        coverage = _coverage(conn)
        spent, yesterday_spent = conn.execute('''SELECT
            COALESCE(SUM(CASE WHEN day >= ? THEN -amount ELSE 0 END), 0),
            COALESCE(SUM(CASE WHEN day = ? THEN -amount ELSE 0 END), 0)
            FROM operations WHERE currency = 'RUB' AND amount < 0 AND transfer = 0
            AND day BETWEEN ? AND ?''', (start.isoformat(), yesterday.isoformat(),
                min(start, yesterday).isoformat(), as_of.isoformat())).fetchone()
    remaining = limit_minor - spent
    days = monthrange(as_of.year, as_of.month)[1] - as_of.day + 1
    return {'as_of': as_of.isoformat(), 'currency': 'RUB', 'limit_minor': limit_minor,
            'spent_minor': spent, 'yesterday_spent_minor': yesterday_spent,
            'remaining_minor': remaining, 'days_left_including_today': days,
            'per_day_minor': max(0, remaining) // days, 'data': coverage}


def evening_operations(db: Path, as_of: date) -> dict:
    with closing(open_readonly(db)) as conn, conn:
        conn.execute('BEGIN')
        start = as_of.replace(day=1)
        return {'data': _coverage(conn), 'today': _totals(conn, as_of, as_of, 3),
                'month': _totals(conn, start, as_of, 3),
                'confirmed_today': _confirmed(conn, as_of, as_of),
                'confirmed_month_to_date': _confirmed(conn, start, as_of)}


def _confirmed(conn: sqlite3.Connection, start: date, end: date) -> bool:
    ranges = conn.execute('''SELECT start, end FROM confirmed_ranges
        WHERE start <= ? AND end >= ? ORDER BY start''', (end.isoformat(), start.isoformat()))
    next_day = start.toordinal()
    for since, through in ranges:
        if date.fromisoformat(since).toordinal() > next_day:
            return False
        next_day = max(next_day, date.fromisoformat(through).toordinal() + 1)
        if next_day > end.toordinal():
            return True
    return False
